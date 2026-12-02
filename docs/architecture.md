# Architecture and module boundaries

This describes how the backend is organised during the architectural rebuild (#80): domain routers for the HTTP API, and supervised worker processes for background work.

## Processes

The container entrypoint (`app.entrypoint`) runs `app.workers.supervisor`. The supervisor applies schema migrations once, then starts each worker as its own process:

| Worker | Module | Responsibility |
|---|---|---|
| `recorder` | `app.workers.recorder` | Recording tasks, schedule supervision, ONVIF events and server motion fallback; and the housekeeping that runs beside them on a timer (`app/housekeeping.py`: retention, pruning of the audit and logs, old run folders, object pictures, the disk watch, storage headroom, storage health). |
| `exporter` | `app.workers.exporter` | Rendering queued export jobs; polls every 2 seconds for queued jobs and cancel requests. |
| `ai` | `app.workers.ai` | Person/vehicle analysis on selected cameras, storing detections and tracks. |
| `rules` | `app.workers.rules` | Evaluating enabled rules over newly stored detections and recording rule events; polls every second, and a rule change nudges it. |
| `background` | `app.workers.background` | Signed webhook delivery and the external heartbeat. |
| `web` | `app.workers.web` | The HTTP API and browser interface (uvicorn serving `app.main:app`). |

Every 5 seconds each worker rewrites a small file in the data volume's `run/` directory (`<worker>.alive`, holding its process id) and then writes a heartbeat to `worker_status`. The supervisor reads the file, never the database, to decide whether a worker is alive: a database that cannot be written for a while (one long transaction, a stalling disk) makes the status page stale but gets no worker killed, and the supervisor's own status writes are logged and skipped when they fail (#336). The supervisor restarts a worker that exits, or whose file has not been rewritten for 30 seconds, after an exponential backoff from 1 to 60 seconds. The failure counter resets after 60 seconds of stable running. While a worker is down, an incident is active (`worker_recorder`, `worker_exporter`, `ai_worker`, `worker_rules`, `worker_background` or `worker_web`), and it recovers once the replacement reports liveness. Webhooks receive recorder incidents as `recording.*` and AI incidents as `ai.*`; the other workers' incidents are `system.*`. When the exporter restarts, any export it was rendering is marked failed. When the AI worker stops, every analysed camera is marked `interrupted`, with an unanalysed coverage interval, until analysis resumes. On SIGTERM the supervisor stops every worker within `NVR_STOP_GRACE_SECONDS` (default 25) in all, under Compose's 30-second `stop_grace_period` after which Docker kills the container without cleanup (#410): the web, exporter, AI, rules and background workers are asked at once (the web worker first, so it stops accepting requests) and given half of that time; the recorder is stopped last and has the rest, at least half, to close and index its segments. A worker still running at its deadline is killed with everything it started. The log says how long each worker took to stop, and which were killed. The workers' states are written for the status page with at most two seconds' wait for the database, so a busy database cannot hold the stop up. Each worker runs as the leader of its own process group: whenever a worker is gone, however it died (stopped for a stalled loop, killed for lack of memory, or stopped on SIGTERM), the supervisor ends anything left in that group, so the FFmpeg processes of a killed recorder never keep running beside the restarted one. `GET /api/system/status` lists every worker's liveness, and reports `degraded` when one is not alive.

**Why a worker was restarted.** The supervisor log line and the incident say why: `exited by itself`; `killed by the supervisor: no heartbeat for 30 s` (the process was alive but its event loop was blocked); `killed by the kernel: a process in the container was killed for lack of memory` (the container's out-of-memory counter rose); or `killed by SIGKILL from outside the supervisor` (usually the host's out-of-memory killer, which a container without its own limit does not count). Exit code -9 is a SIGKILL, and the first two need different fixes. The incident also carries the worker's memory at its last sample (every 5 seconds), its peak, and the container's memory limit. A worker whose event loop is blocked for 5 seconds or more logs `the event loop was blocked for N s`, which names the moment to look at. The AI worker writes each frame's results to the database off its event loop, so a busy database delays one camera and cannot stop the heartbeat for all of them.

The database is the source of truth. When the web process saves something the recorder must act on, it sends a nudge over a Unix socket in the data volume's `run/` directory (`app.workers.control`). It then waits up to 10 seconds for the worker to confirm it has acted, which keeps the ordering callers had in-process (for example, recording has stopped before an archive request returns). The recorder also reconciles every camera from the database every 5 seconds, so a lost nudge only delays the change. Inside the supervised web process, `app.state.recorders`, `app.state.exports`, `app.state.detectors` and `app.state.rules` are `RecorderClient`, `ExportClient`, `DetectionClient` and `RulesClient`. They send these nudges in place of the in-process managers, and no background loop runs in the web process.

Without the supervisor (tests, `uvicorn app.main:app --reload`), `create_app()` runs every manager in-process, as before.

Media leases for playback, snapshots and downloads are shared `flock` locks on the files themselves (`app.retention`). Retention cleanup and footage deletion in any process take a non-blocking exclusive lock before unlinking, and a crashed holder's locks disappear with it. Exports in progress are also protected by their `export_sources` reservation in the database.

## Live video

`/api/cameras/{id}/live/stream` is an authenticated WebSocket. It needs a session cookie or an API token with the `media` scope, and it refuses cross-origin browser handshakes. It delivers fragmented MP4 for Media Source Extensions: a JSON `init` message (MIME type with codecs, profile, audio), the binary initialization segment, then binary media fragments of about 300 ms each.

FFmpeg copies the camera's H.264 video without re-encoding it, except for cameras the NVR must mask: their video is transcoded to H.264 with the privacy mask drawn in, in a separate shared stream, so masked and unmasked viewers never share one (see [privacy masks](privacy-masks.md)). Open streams stop when the camera's masks or a viewer's unmasked grant change. When an administrator has enabled the camera's audio, the audio is transcoded to mono AAC in the same stream. It is always transcoded, even when the camera already sends AAC, which keeps one code path for every camera audio codec. `app.live_hub` keeps one camera connection per camera, profile, audio and mask combination, shared by every viewer. A late viewer starts at the most recent keyframe fragment, so it decodes immediately. The connection closes 5 seconds after the last viewer leaves. A viewer that cannot keep up is disconnected (`4408`) rather than holding the shared stream back.

`quality=low` uses the configured substream and falls back to the main stream. Refusals send a JSON message and close with a code that mirrors HTTP: `4401`/`4403` authentication, `4404` unknown camera, `4410` archived, `4415` unsupported codec, `4429` no free viewer slot, `4502` camera stream failure. An unsupported-codec refusal (for example H.265, detected from the probed codec or the initialization segment) names the MJPEG `fallback` URL. The existing MJPEG and MP3 endpoints remain, and the sixteen video and sixteen audio slots are shared across both transports.

Beneath those limits sits one on connections themselves (`app/connection_guard.py`, #546): the web worker holds at most 512 at once (`NVR_WEB_MAX_CONNECTIONS`; a live socket is one of them) and closes a connection that has not sent a whole first request, its request line and headers, within 10 seconds (`NVR_WEB_FIRST_REQUEST_SECONDS`). At the limit a new connection takes the place of the one that has waited longest without a request, so the health check keeps answering through a flood of idle connections; when every connection is doing real work a new one is turned away, except for sixteen more from the machine itself. Every process raises its own open-file limit at start (`app/open_files.py`), and `compose.yaml` gives the container 65,536.

## Composition

- `app.main` is the ASGI app the web worker serves. It only builds the application with `create_app()`.
- `app.application.create_app(start_workers=True)` owns the middleware, the lifespan, and router registration. The lifespan applies schema migrations, then starts the export, webhook, heartbeat, recording, detection and rules managers. `start_workers=False` serves the API without background loops.
- `app.api.ROUTERS` lists every domain router in registration order. The browser interface router (`app.api.web_interface`) is registered after all of them, so its client-route catch-all can never shadow an API route; paths under `/api/` and `/assets/` that match nothing return a JSON `404` instead of the interface.

## Browser interface

`web/` is a React and TypeScript single-page application built by Vite into `app/web_dist`. `app.api.web_interface` serves it at the site root with a strict Content-Security-Policy: hashed files under `/assets/` are cached as immutable, and every other non-API path returns the application page so client routes (`/live`, `/playback`, `/cameras`, `/settings/…`) survive a reload. The preview address `/next/…` permanently redirects (`308`) to the same path at the root. If the interface has not been built, the page returns `503` while the API keeps working. The building blocks are:

- `api/client.ts`: same-origin fetch with typed `ApiError`s, a session-expiry signal, and `latestOnly` so overlapping requests never let an older response win.
- `api/queries.ts`: TanStack Query hooks for server state.
- The shell: role-gated navigation, plus a status area that reports live-video freshness, recording-write health, incidents and export jobs separately.
- Site branding: the accent colour is adjusted until it reaches 4.5:1 contrast in both themes, and status colours are never branded.
- Theme: a per-user preference stored on the server (`/api/me/preferences`).
- Drawers that return focus to whatever opened them.
- Workspace state (`features/*/store.ts`, Zustand) belongs to one signed-in person and is cleared on sign-out or a change of user. Only harmless table preferences are kept in browser storage; selections, drafts and secrets never are.
- Editor drafts (`features/admin/tabDraft.ts`, `features/admin/drafts.tsx`): explicit Save and Revert, refreshes that never overwrite edits, partial-save outcomes, and one leave guard for route changes, sign-out and closing the tab.
- Live video (`features/live/LivePlayer.ts`): the fMP4 WebSocket described above through Media Source Extensions, with the MJPEG fallback when the browser cannot decode the stream. In that fallback ("compatibility mode") the player reads the stream of pictures itself (`features/live/pictureStream.ts`) and puts each into the tile's `<img>`, rather than giving the stream's address to the `<img>`: it then knows when a picture arrived and when the stream ended (the server ends it on purpose when masks or access change), and a tile is "Live" only on its own pictures, never on the camera-wide `live/status`. In both modes a watchdog drops a connection that has given nothing (20 seconds before its first data, 10 seconds after) and asks again with the same growing wait, 1 to 30 seconds; a refusal that will not change (401, 403, 404, 410) is shown and not retried.
- Playback (`features/playback`): one wall-clock-driven `PlaybackClock` shared by every tile, site-time helpers in `lib/zonedTime.ts`, and microsecond frame positions.

## Domain routers (`app.api`)

| Module | Responsibility |
|---|---|
| `system` | Liveness check used by Compose (`/healthz`). |
| `identity` | First-run administrator, local sign-in/out, Entra OIDC, session administration. |
| `site_settings` | Display (time zone/format) settings and site branding, including public branding. |
| `live_views` | Personal and shared saved views and per-user live workspace state. |
| `policies` | Camera groups and membership; group/camera schedules, retention and storage placement. |
| `cameras` | Camera inventory, stream sources and profiles, credential rotation, audio probing, motion sources. Owns `camera_view`, `insert_camera` and discovery probe bookkeeping. |
| `onboarding` | ONVIF discovery and candidates, CSV import, reviewed bulk updates. Builds on `cameras`. |
| `ai_settings` | Per-camera, per-group and runtime person/vehicle detection settings. |
| `live_media` | Authenticated live video/audio delivery. It asks `app/live_places.py` for a viewer's place (tiles per person, token and wall, streams, compatibility tiles, conversions, audio) and holds no counter or limit of its own. |
| `live_alarms` | Camera neighbours, the feed of alarms that pop into Live, and video wall sign-in. |
| `footage` | Segments, coverage, motion and AI events, archive/restore, footage deletion, preservation holds. |
| `playback` | Synchronized timeline, segment media, snapshots and frame navigation. |
| `export_jobs` | Export job submission, status, cancellation, download and evidence verification. |
| `alerts` | Incidents, webhooks and the external heartbeat. |
| `operations` | Administrator system status and opt-in diagnostics. |
| `web_interface` | The browser interface: the built application, its hashed assets and the `/next/` redirect. Registered after every API router. |

Routers may import public helpers from another router only in one direction (for example `onboarding` → `cameras` → `policies`). They never import `app.main` or `app.application`. Shared constants that several layers need live in small modules (`app.viewing` for live admission limits, `app.version` for the release identifier).

Domain logic that does not depend on HTTP (recording, retention, storage, exports, incidents, webhooks, heartbeat, detection, discovery, scheduling) stays in the existing top-level `app` modules, and routers call into it.

## Authorization

`app.principal` resolves the caller. Every route that needs a signed-in user declares one of two annotated dependencies:

- `CurrentUser`: any signed-in administrator or operator.
- `Administrator`: administrators only (403 otherwise).

Both yield a `Principal` (`id`, `username`, `role`, and for API tokens `scopes`/`token_id`) that also supports `principal["id"]` style access. A bearer API token resolves to its creating administrator, limited by scope: an endpoint marked `@requires_scope("media")` or `@requires_scope("export")` needs that scope, administrator routes need `admin`, other reads need `read`, and other changes need `admin`. The OpenAPI document publishes the result as `x-required-scope`. Unauthenticated routes are deliberate: setup status/bootstrap, sign-in, OIDC, public branding, health, video wall sign-in (`POST /api/wall/session`, which takes a token) and sign-out, push notification thumbnails (behind short-lived signed links), and the browser interface's page and assets (which contain no data). A video wall exchanges a token with exactly the `read` and `media` scopes for an `nvr_wall` session cookie. `current_user` honours that cookie only when no person's session is present, re-checks the token on every request (so revoking it ends the session), and allows only the routes in `app.principal.WALL_ROUTES`, which watching needs. Tests replace identity by overriding `app.principal.current_user` or `app.principal.administrator` in `app.dependency_overrides`.

## Database

- `app.store.connect()` opens the SQLite database named by `NVR_DB_PATH` in autocommit mode, with foreign keys enforced and a 10 second busy timeout. The database runs in WAL mode, set when migrations are applied, so separate processes can read while one writes.
- **How big the database is, and why.** Settings, General shows the database's size and its largest tables; `/metrics` has them as `nvr_database_bytes` and `nvr_database_table_bytes`. Which tables hold the space takes reading every page, so it is measured once a night, straight after the nightly integrity check (`app/db_size.py`), and kept in `nvr.sqlite3.table-sizes.json` beside the database.
- **Each object's first picture is a file, not a row's content** (`app/track_pictures.py`, #512): `<camera's folder>/pictures/<YYYYMMDD>/<track id>.jpg` on the camera's recordings volume, with `track_keyframes` holding only where it is. It is deleted when the object's detections expire with the camera's retention (a trigger notes the file, the recorder's retention pass deletes it), counted in the storage forecast and in `nvr_track_picture_bytes`, and never served as it is: the thumbnail and alarm-picture routes read it and draw the privacy masks over it. Pictures stored before this stay in their rows until they age out; the table is not rewritten on upgrade.
- The write-ahead log file (`nvr.sqlite3-wal`) is brought back to at most `NVR_DB_LOG_LIMIT_MB` (128 by default) whenever it can be reset, and emptied after the nightly check and after each backup (`store.shrink_log`): a long read holds it open and it grows meanwhile. Its size is in `/metrics` (`nvr_database_log_bytes`).
- Keep write transactions short. Use explicit `BEGIN IMMEDIATE … COMMIT` when several statements must apply together.
- Schema changes are made only through versioned migrations in `app.migrations` (see the README's upgrade section). No module creates or alters tables at runtime.
