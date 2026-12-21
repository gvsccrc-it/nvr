# Workplace NVR

A self-hosted network video recorder for workplace cameras. This branch includes secure first-run administration, local and Microsoft Entra sign-in, camera discovery and configuration, ONVIF motion-event recording with bounded pre/post-roll, optional server-side motion fallback, continuous and scheduled recording policies, retention and preservation controls, archived-camera history, authenticated live viewing and synchronized playback, evidence ZIP exports, administrator-controlled opt-in camera audio, and local person/vehicle analysis with validated OpenVINO provider/model selection. See the [rebuild acceptance report](docs/acceptance/rebuild.md) for what has been verified and the deployment checks that still require real cameras, a real tenant, reference hardware or workload measurements, and [console acceptance and operating limits](docs/console-acceptance.md) for the enforced resource bounds.

## Requirements

- Docker Engine with the Compose plugin
- A host with a persistent filesystem for the Compose volumes
- Docker Engine with Linux host-network support and the Docker Compose plugin

**Before you run it for real, go through the [production checklist](docs/production-checklist.md)**: closing the port to the camera network, HTTPS, the first administrator, a pinned image, backups, clocks, disks, memory, hardening, upgrades, sizing and monitoring, in one place.

## Start the stack

The default stack uses the validated Linux host-network arrangement:

```sh
docker compose pull
docker compose up -d
docker compose logs -f nvr
```

`compose.yaml` names a **released version** of the image (`ghcr.io/gvsccrc-it/nvr:X.Y.Z`), and that is what a production server should run: restarting the stack, to change a setting for example, never changes the version. Upgrading is a deliberate step: Settings, **Updates** gives the commands and the way back ([docs/guided-updates.md](docs/guided-updates.md)). The `edge` tag is something else: the build of the latest merge to `main`, republished on every merge, with nothing between a merge and your server. **`edge` is for a test machine only, never a production server.** Every build is also published as `sha-<commit>`, which is how the Updates page names the exact image to go back to. The tested deployment uses Linux host networking so camera discovery, ONVIF events, and camera stream access share the host's camera-network routes. The web interface listens on `http://<server>:8280` by default; set `NVR_PORT` in `.env` to choose another host port. Host networking exposes that listener directly on the host, so protect it with the host firewall or approved gateway. Create the first local administrator on a trusted setup network. No default account or password is shipped. The setup endpoint is permanently closed as soon as the first administrator is committed to the database. Configure TLS through the approved workplace gateway. The session cookie is marked Secure automatically when `NVR_PUBLIC_URL` is an `https://` address (or set `NVR_COOKIE_SECURE=true`), and Settings warns when it is not while the page is served over HTTPS.

**Deployment hardening.** `compose.yaml` runs the NVR with every Linux capability dropped (`cap_drop: ALL`), with `no-new-privileges`, and with an init process (`init: true`) that reaps anything left when a worker is killed. The NVR needs no capabilities; only disk health (SMART) adds one back, as its comments describe. A memory limit (`mem_limit`) is offered, commented out: allow about 1 GiB, plus 150 MiB per camera, plus 1 GiB per export running at once, more with AI on many cameras, and check `docker stats` under load before setting it tightly. The base images are pinned by digest in the `Dockerfile`, and the remote-access overlays pin their tunnel images by version and digest; Dependabot proposes updates to all of them weekly.

The `nvr-data` volume stores the database and account/session state. `nvr-secrets` stores the generated credential-encryption key with owner-only file permissions. `nvr-recordings` stores the MP4 segments. All three survive container replacement and host reboot as long as Docker's volume data is retained. Back up and protect the data and secrets volumes together; a database-only export does not contain the key needed to decrypt camera URLs.

## Configuration

| Variable | Default | Purpose |
|---|---:|---|
| `NVR_PORT` | `8280` | Host listening port for the web application |
| `NVR_SESSION_HOURS` | `12` | Session lifetime, clamped to 1–168 hours |
| `NVR_LISTEN_HOST` | every address | The one address of this machine the interface is served on: the management network's address, or `127.0.0.1` behind a tunnel or proxy on the same machine (the Tailscale and Cloudflare overlays set that). Not set, it is served on every network the host is on, the camera network included; the hardening page then shows a standing warning. Anything that is not an IP address stops start-up with a message |
| `NVR_FAILOVER_LINK_PORT` | `8443` | The port of the failover link's own HTTPS listener, which serves only the endpoints two failover NVRs call on each other, with a certificate the NVR makes for itself (see [failover recorder](docs/failover-recorder.md)). It is open only while failover is on; open it to the other NVR only. `0` turns it off. Must not be the web interface's port |
| `NVR_FAILOVER_LINK_HOST` | `NVR_LISTEN_HOST` | The address of this machine the failover link is served on, when it is not the interface's own (behind a tunnel on `127.0.0.1`, the address the other NVR reaches this one by) |
| `NVR_COOKIE_SECURE` | `false` | Set `true` behind HTTPS so session cookies are HTTPS-only |
| `NVR_PUBLIC_URL` | unset | Public HTTPS origin used to construct the fixed Entra callback URL, and the origin and relying party of passkeys |
| `NVR_WEBAUTHN_RP_ID` | unset | Optional parent domain for passkeys, to share them between hosts |
| `NVR_TRUST_FORWARDED_FOR` | false | Count sign-in attempts by the last `X-Forwarded-For` address; only behind a proxy you control (older; prefer `NVR_TRUSTED_PROXIES`) |
| `NVR_TRUSTED_PROXIES` | none | Addresses or networks of your reverse proxy or tunnel: forwarded client address, HTTPS and host are believed only from these; see [remote access](docs/remote-access.md) |
| `NVR_LOCAL_NETWORKS` | none | Networks counted as local besides the private, loopback and link-local ranges. Listing a tunnel's range here is how people on that tunnel are made to count as at the site |
| `NVR_REMOTE_NETWORKS` | none | Networks counted as remote even though they are private ranges: a VPN or a link between sites. Wins over everything else |
| `NVR_TUNNEL_NETWORKS` | none | A tunnel's address range. People in it count as remote unless the range is also in `NVR_LOCAL_NETWORKS`. The WireGuard overlay sets it (`WG_TUNNEL_NETWORKS`, `10.13.13.0/24` unless changed); the network of any `wg*`, `tun*` or `tap*` interface on the host is found by itself |
| `NVR_HWACCEL` | auto | Graphics-chip video work: `auto`, `none`, or `nvenc`, `qsv`, `vaapi`; see [H.265 and hardware acceleration](docs/hevc-and-acceleration.md) |
| `NVR_VAAPI_DEVICE` | first render device | The `/dev/dri/renderD*` device VAAPI and Quick Sync use |
| `NVR_ALLOWED_ORIGINS` | none | Extra browser origins allowed to open the live video socket and to make requests that change something (`NVR_PUBLIC_URL` is always allowed) |
| `NVR_MAX_REQUEST_BYTES` | `8388608` | The largest request body accepted; larger ones are refused with 413 before sign-in |
| `NVR_LOG_FORWARD_URL` | unset | Forward logs off-host: `syslog+tcp://host:514`, `syslog+tls://host:6514`, `otlp+http://host:4318` or `otlp+https://…`; see [metrics and log forwarding](docs/metrics-and-log-forwarding.md) |
| `NVR_CAMERA_ALLOW_LOOPBACK` | `false` | `true` lets a camera address be on this machine itself (`127.0.0.1`, `::1`), for cameras fed through a restreamer on the same machine. Refused otherwise; the hardening page warns while it is on. See [camera onboarding](docs/camera-onboarding.md#which-camera-addresses-the-nvr-connects-to) |
| `NVR_HARDENING_PROBE_GAP_SECONDS` | `3600` | The least time between two hardening probes of the same camera (asking whether it offers RTSPS or HTTPS); see [camera hardening](docs/camera-hardening.md) |
| `NVR_AI_ATTRIBUTE_MODEL_PATH` | `/opt/nvr/models/vehicle-attributes-recognition-barrier-0039.xml` | The optional vehicle attribute model (type and colour); without it Vehicle type search is switched off; see [attribute search](docs/attribute-search.md) |
| `NVR_AI_REID_MODEL_PATH` | `/opt/nvr/models/person-reidentification-retail-0287.xml` | The optional person re-identification model for **Find similar**; without it a description from the pixels is used; see [find similar](docs/find-similar.md) |
| `NVR_AI_CLIP_MODEL_DIR` | `/opt/nvr/models/clip` | The optional CLIP-family image-text model (OpenVINO encoders, `vocab.json`, `merges.txt`) for natural-language search; without it results are ranked by the attributes named; see [natural-language search](docs/natural-language-search.md) |
| `NVR_AI_REDACTION_MODEL_DIR` | `/opt/nvr/models/redaction` | The optional face and licence-plate detectors (`face.xml/.bin`, `plate.xml/.bin`, OpenVINO SSD-style) for blurring exports; without them redaction is not offered; see [export redaction](docs/export-redaction.md) |
| `NVR_PLATE_MODELS_DIR` | `/opt/nvr/models/plates` | The licence plate models built into the image (a detector and a recogniser each for Worldwide and Europe); the administrator picks the region under Settings > Licence plates; see [licence plates](docs/licence-plates.md) |
| `NVR_POSE_MODELS_DIR` | `/opt/nvr/models/pose` | The pose model for fall detection (MediaPipe Pose Landmarker lite, Apache-2.0), built into the image; an aid that can miss falls, off for every camera until chosen under Settings > Fall detection; see [fall detection](docs/fall-detection.md) |
| `NVR_SIMILAR_EXTENSION` | `on` | `off` makes Find similar compare in memory instead of using the `sqlite-vec` extension (same answers) |
| `NVR_SMART_DEVICES` | unset | Which disk holds each storage volume, for SMART disk health: JSON from volume name to device, such as `{"default":"/dev/sda"}`; see [disk health](docs/disk-health-and-retention-forecast.md) |
| `NVR_LOG_FORWARD_CA` / `NVR_LOG_FORWARD_LEVEL` / `NVR_LOG_FORWARD_QUEUE` | system CAs / `INFO` / `2000` | CA bundle for TLS, lowest level forwarded, records allowed to wait |
| `NVR_OIDC_TENANT_ID` | unset | Microsoft Entra workforce tenant GUID |
| `NVR_OIDC_CLIENT_ID` | unset | Entra app registration client ID |
| `NVR_OIDC_CLIENT_SECRET` | unset | Entra app registration client secret; supply through a secret manager, better as a file (next row) |
| `NVR_OIDC_CLIENT_SECRET_FILE` | unset | Path of a file holding the client secret (a Docker or Compose secret), used when `NVR_OIDC_CLIENT_SECRET` is empty: the preferred form, so the secret is not in the container's environment (#547) |
| `NVR_OIDC_SESSION_SECRET` | unset | Long random key for the short-lived signed OIDC state cookie |
| `NVR_OIDC_SESSION_SECRET_FILE` | unset | Path of a file holding the session key, used when `NVR_OIDC_SESSION_SECRET` is empty (preferred, as above) |
| `NVR_OIDC_ADMIN_ROLES` | unset | Comma-separated Entra app-role values mapped to NVR administrators |
| `NVR_OIDC_OPERATOR_ROLES` | unset | Comma-separated Entra app-role values mapped to NVR operators |
| `NVR_DISCOVERY_INTERFACE` | unset | Optional IPv4 address of the NVR host interface attached to the camera VLAN |
| `NVR_BACKUP_PASSPHRASE_FILE` | unset | **Preferred:** path of a file holding the backup passphrase (a Docker or Compose secret), so it is not in the container's environment (#547) |
| `NVR_BACKUP_PASSPHRASE` | unset | Enables encrypted configuration backups (at least 16 characters); used in place of the file when set |
| `NVR_BACKUP_KEEP` | `14` | Number of configuration backups kept |
| `NVR_LIVE_TILES_PER_PERSON` / `NVR_LIVE_TILES_PER_WALL` | `16` / `16` | Live tiles one person or API token, and one video wall, may have open at once ([live video](docs/live-video-ready.md)) |
| `NVR_LIVE_STREAMS` | `32` | Distinct camera streams open for live viewers on the whole server |
| `NVR_LIVE_MJPEG_PER_PERSON` / `NVR_LIVE_MJPEG` | `2` / `4` | Compatibility-mode (MJPEG) live tiles, for each person and in all |
| `NVR_LIVE_CONVERSIONS` | `6` | Live streams re-encoded at once, H.265 conversions and cameras with a privacy mask the NVR draws in together ([privacy masks](docs/privacy-masks.md)) |
| `NVR_EXPORT_QUEUE_PLACES` | `8` | Exports queued or running at once for the whole NVR, one place kept for case packages ([evidence packages](docs/evidence-packages.md)) |
| `NVR_EXPORTS_PER_PERSON` / `NVR_EXPORTS_PER_ADMINISTRATOR` | `2` / `4` | Exports one person may have queued or running at once |
| `NVR_EXPORT_JOB_HOURS` | `6` | How long one whole export may run before it is stopped and fails |
| `NVR_REDACTION_REVIEW_PLACES` / `NVR_REDACTION_REVIEWS_PER_PERSON` | `2` / `1` | Redaction reviews queued or being prepared at once, in all and for each person ([export redaction](docs/export-redaction.md)) |
| `NVR_REDACTION_REVIEW_HOURS` | `2` | How long preparing one redaction review may take |
| `NVR_VAPID_SUBJECT` | `NVR_PUBLIC_URL` when HTTPS | Contact given to push services that deliver alarm notifications (`mailto:` or `https://`) |
| `NVR_PUSH_EXTRA_HOSTS` | none | Extra push-service hosts a device may subscribe with, besides the browsers' own (comma-separated) |
| `NVR_UPDATE_CHECK` | `true` | `false` turns the release check off for the whole installation: no request is made at all ([guided updates](docs/guided-updates.md)) |
| `NVR_UPDATE_FEED_URL` / `NVR_UPDATE_IMAGE` | GitHub's releases / `ghcr.io/gvsccrc-it/nvr` | A different releases feed (a mirror), and the image the upgrade commands name |
| `NVR_LOG_FORWARD_HEADERS` | none | HTTP headers added to OTLP log requests, `Name=value,Name2=value2` (a token for the collector); never logged |
| `NVR_LOG_FORWARD_HEADERS_FILE` | unset | Path of a file holding those headers, used when `NVR_LOG_FORWARD_HEADERS` is empty |
| `NVR_MS_LOGIN_URL` / `NVR_MS_GRAPH_URL` | Microsoft's public cloud | The sign-in and Graph addresses for sending mail through Microsoft 365, for a national cloud |
| `NVR_SEGMENT_SECONDS` | `60` | Length of each recorded segment, 10 to 3600 seconds |
| `NVR_MOTION_BUFFER_PATH` | `.motion-buffer` in the recordings folder | Where motion-only cameras keep the seconds before an event until it is confirmed. On the recordings disk by default, so it cannot fill the disk the database is on; cleared each time the recorder starts |
| `NVR_MOTION_BUFFER_CAMERA_MB` | `256` | The most one camera's motion buffer may hold on disk (16 to 16384). The oldest of it is removed past this, and the buffer shrinks to 32 MB a camera while its disk has under 2 GB free (or under 2% of a larger disk) |
| `NVR_STORAGE_PRESSURE_FREE_BYTES` | `1073741824` | Free space below which a volume reports storage pressure (0, for no reserve, to 1 TiB) |
| `NVR_TIER_CACHE_PATH` / `NVR_TIER_CACHE_BYTES` | beside the database / 2 GiB | Where footage fetched back from a cold tier is cached, and how much (at least 64 MiB) |
| `NVR_FOOTAGE_CHAIN_KEEP_DAYS` | `365` | How long the signed-footage chain keeps the links of removed footage, 90 to 3650 days ([signed footage](docs/signed-footage.md)) |
| `NVR_DB_LOG_LIMIT_MB` | `128` | The size the database's write-ahead log is brought back to once it can be reset, 16 to 4096 |
| `NVR_DB_SYNCHRONOUS` | `NORMAL` | SQLite's `synchronous` setting. `FULL` or `EXTRA` wait for the disk on every write (slower; nothing is lost in a power cut). `OFF` is accepted and is **not for a production server**: a crash or power cut can then damage the database. Leave it unless you know why |
| `NVR_HEAVY_REQUESTS` | `4` | How many Insights reports, heatmaps, searches and rule tests run at once, 1 to 64; another is answered "busy, try again" |
| `NVR_HEAVY_REQUEST_SECONDS` | `30` | How long one of those may run before it is stopped and answered that the range was too large, 1 to 600 |
| `NVR_STOP_GRACE_SECONDS` | `25` | How long a worker is given to stop before it is killed, 1 to 600; keep it under the container's `stop_grace_period` |
| `NVR_WEB_MAX_CONNECTIONS` | `512` | The most connections the web interface holds at once, 16 to 16384. Live video sockets count. At the limit a new connection takes the place of the one that has waited longest without sending a request |
| `NVR_WEB_FIRST_REQUEST_SECONDS` | `10` | How long a new connection has to send its first request before it is closed, 1 to 300 |
| `NVR_WORKER_START_SECONDS` | `300` | How long a worker may take to start before it is treated as hung, 30 to 3600 |
| `NVR_ONVIF_TIMEOUT_SECONDS` | `8` | How long an ONVIF request to a camera may take, 1 to 120 |
| `NVR_TAMPER_SAMPLE_SECONDS` | `15` | Seconds between tamper-detection samples of a camera, 1 to 3600 |
| `NVR_SMART_INTERVAL_SECONDS` | `21600` | Seconds between SMART disk-health readings, 60 to 604800 |
| `NVR_SMARTCTL` | found on `PATH` | The `smartctl` program to run, when it is not on `PATH` |
| `NVR_AI_CPU_THREADS` | `2` | Processor threads the detector may use, 1 to 8 |
| `NVR_AI_MODEL_PATH` / `NVR_AI_MODEL_DIRECTORY` | built into the image / `/data/models` | The person and vehicle detection model, and the folder uploaded models are kept in |
| `NVR_AI_PLATE_LABEL` | `2` | Which label of the optional redaction plate detector means "plate" |
| `NVR_PLATE_DETECTOR_MODEL_PATH` / `NVR_PLATE_RECOGNISER_MODEL_PATH` | built into the image | The older single-region plate models, used when the regional ones are absent |
| `NVR_FACE_MODELS_DIR` | `/opt/nvr/models/faces` | The face models for the face watch, built into the image |

**How a setting reaches the server.** Put it in `.env` beside `compose.yaml` (start from `.env.example`). Compose reads `.env` only to fill in `compose.yaml`, so only the names listed under `environment:` in that file reach the NVR: every setting in the table above is listed there, and a test keeps the two the same. A setting that is not set is left unset in the container, and the default applies. After a change run `docker compose up -d`; `docker compose config` shows what the service will be given.

A number that cannot be read (`30s` for `30`) or is outside its limits never stops the server: the default or the nearest limit is used, and one line in the log names the setting and the value used.

**Not for you to set.** These are fixed by `compose.yaml`, or set by the NVR itself: `NVR_DB_PATH`, `NVR_RECORDINGS_PATH`, `NVR_STORAGE_VOLUMES`, `NVR_CREDENTIAL_KEY_PATH`, `NVR_BACKUP_PATH` and `NVR_LISTEN_PORT` (the paths and port inside the container; change the volumes and `NVR_PORT` instead), `NVR_BUILD_COMMIT` (the commit the image was built from), and `NVR_SUPERVISED`, `NVR_STARTED_AT` and `NVR_CONTROL_DIR` (how the worker processes find each other).

**Connections and open files.** The web interface holds at most 512 connections at once (`NVR_WEB_MAX_CONNECTIONS`) and closes one that has not sent a request within 10 seconds (`NVR_WEB_FIRST_REQUEST_SECONDS`), so a machine that opens connections and sends nothing cannot make the interface unreachable. That is far above what viewing needs: the live-view limits allow 16 video and 16 audio streams in all, and each open tab makes a handful of short background requests. `compose.yaml` lets the container hold 65,536 open files (`ulimits`), and each worker raises its own limit to that at start. A server with its own `compose.yaml` should copy the `ulimits` section across.

**Container logs.** Every service's log is bounded in the Compose files: the NVR keeps at most five files of 20 MB (100 MB), each tunnel three of 10 MB. Without that, Docker keeps every line for ever on the system disk. To keep more, raise `max-size` or `max-file` under `logging:` in `compose.yaml`; to send logs elsewhere as well, see `NVR_LOG_FORWARD_URL`. The web server's access log holds only the requests that failed (status 400 and above), not a line for every request.

**First-time setup needs a one-time code.** While no account exists the NVR makes a random setup code each time it starts, prints it once in its log, and keeps it in a file only the service user can read (`/secrets/setup-code`). Creating the first administrator needs it, from any address, so whoever reaches the port first cannot take the NVR over:

```sh
docker compose logs nvr | grep "setup code"
```

Open the NVR in a browser, choose the administrator's username and password, and enter the code (either case, with or without the dashes). It stops working the moment the administrator exists, and the file is removed. Five wrong codes in a minute and every attempt waits a minute; each wrong code is in the security log. If the log also says the database "looks lost or misplaced", stop: the NVR found footage from an earlier installation beside an empty database, and [database recovery](docs/database-recovery.md) is the page to read before starting again.

Still place the NVR behind the workplace VPN or approved gateway, then use HTTPS and enable secure cookies.

## Using the interface

Open `http://<server>:8280/` in a current Chromium, Firefox or Safari browser. The interface has four workspaces:

- **Live**: 1, 4, 9 or 16 tiles; cameras, groups, and personal or shared saved views; focus and restore. Video arrives as fragmented MP4 over an authenticated WebSocket and plays through Media Source Extensions, falling back to MJPEG when the browser cannot decode the camera's codec. Tiles show whether video is live, stale, reconnecting or unavailable; live video does not prove that footage is being recorded, which the status area reports separately.
- **Playback**: synchronized playback of up to 16 cameras on one timeline in the site's time zone, with motion, person/vehicle and unanalysed-coverage tracks, event and frame stepping, investigation filters, marks, and evidence exports. Exports are listed in the status drawer, where a failed export can be retried.
- **Cameras**: the inventory, a per-camera editor (General & Connection, Recording, Motion, AI, PTZ, Privacy, Neighbours, Schedule & Retention, Health & History) with an on-request preview, **Add Cameras** (Discover, Quick Add from an address and login, Bulk Add, Manual Add, CSV Import; see [camera onboarding](docs/camera-onboarding.md)), reviewed bulk changes, **Groups & Policies**, and **Rules** (people or vehicles entering a zone, crossing a line, staying too long or moving the wrong way, with a 24-hour test mode and actions: signed webhooks, MQTT, Slack, Teams and ONVIF relay pulses; see [rules](docs/rules.md)). Operators see read-only details.
- **Settings** (administrators): General, Appearance & branding, Users & access (sessions and API tokens), Recording & storage (volumes and configuration backups), Notifications (webhooks and heartbeat), Integrations, and Diagnostics.

The status area's **Alarms** chip opens the alarm inbox from every workspace: acknowledge, assign, comment on and resolve the alarms rules raise, with a snapshot, a clip and Open in Playback (see [alarms](docs/alarms.md)). Each person can turn on push notifications for alarms on their own devices, with per-rule choices and quiet hours; set `NVR_VAPID_SUBJECT` to a contact address push services can use.

Rules can pop their alarms into Live: each person who opts in sees the alarm's camera and its neighbouring cameras in a temporary layout, with Return to my view. Video wall mode at `/wall` rotates shared views full screen for monitors and pops alarms in, signed in with an API token limited to `read` and `media` (see [alarms in Live and video walls](docs/live-alarms-and-video-wall.md)).

ONVIF PTZ cameras can be moved from Live and the camera editor (buttons, keyboard and touch, click-to-centre), with presets, scheduled patrol tours and a control lease so one person drives a camera at a time (see [PTZ](docs/ptz.md)).

360° fisheye cameras can be dewarped in Live (panorama, double panorama, one to four virtual PTZ views with pan and zoom by drag, wheel, touch and keyboard, kept in saved views), and an export can render a chosen view (see [360° cameras](docs/fisheye-dewarping.md)).

Hold Talk on a Live tile to speak through a camera's speaker over the ONVIF audio backchannel, one person at a time, audited (see [Two-way audio](docs/two-way-audio.md)).

Settings, Updates tells administrators when a newer release is out, with its notes and whether it migrates the database, runs a pre-update backup and then shows the exact host commands to upgrade and roll back; the NVR never runs them and has no Docker access (see [Guided updates](docs/guided-updates.md)).

Settings, Capacity planner estimates the disk, write speed, network and processing a set of cameras needs, from this installation's measured bitrates or stated defaults, with its assumptions listed and exportable; it is an estimate, not a certification of capacity (see [Capacity planner](docs/capacity-planner.md)).

Privacy masks black out areas of a camera's picture everywhere: written to cameras that support ONVIF masks, and otherwise drawn by the NVR into every live view, recording, snapshot and export. Administrators can see unmasked footage only for a stated, audited reason (see [privacy masks](docs/privacy-masks.md)).

Access grants limit which cameras an operator sees, by camera group or for everyone holding an Entra role, optionally until an expiry; hidden cameras, their footage, alarms and exports behave as if they did not exist (see [camera access grants](docs/access-grants.md)).

The viewing audit records who watched which camera live or in playback, from when to when, and every export, download and snapshot; administrators report it per person or per camera for a date range, download it as CSV, and set how long it is kept apart from footage (see [viewing audit](docs/viewing-audit.md)). The **security log** (Settings › Security log) shows every recorded change to accounts, sign-in, tokens, access and settings, filtered by date, person and action, with a CSV export and its own retention period (see [security log](docs/security-log.md)).

`/metrics` serves Prometheus metrics to an API token with the `metrics` scope, and the logs can be forwarded as syslog (TCP or TLS) or OTLP, scrubbed of camera addresses and credentials and never blocking the NVR (see [metrics and log forwarding](docs/metrics-and-log-forwarding.md)).

Camera tamper detection notices a covered, moved or defocused camera by comparing a small frame from it with a learned view, raises an incident that recovers when the view returns, and can trigger rules; it is off until switched on per camera (see [camera tamper detection](docs/tamper-detection.md)).

Disk health reads SMART for the disks behind the recording volumes where the container is given them (and says "not available" where it is not), and a retention forecast shows which cameras will not keep their policy at their recent write rate and what to change; both raise incidents (see [disk health and retention forecast](docs/disk-health-and-retention-forecast.md)).

Settings > Camera hardening reports cameras using well-known default passwords, plain RTSP or ONVIF over HTTP where a secure alternative is offered, and addresses outside the camera network; findings can be acknowledged with a reason and stay hidden until their condition changes. Nothing is tried against a camera, and checks never contact one more than once an hour (see [camera hardening](docs/camera-hardening.md)).

Playback > Find by attributes searches people and vehicles across cameras by colour, vehicle type, direction and where they passed, lists the time that was not analysed above the results so "no match" is never confused with "not looked at", and opens Playback at the moment of any result (see [attribute search](docs/attribute-search.md)). **Find similar** on a result lists the closest-looking people or vehicles on every camera you may see (the same camera included), best matches first and then shown in time order, each with a similarity score; it is offered on the cards of the attribute results, and by default compares colour appearance, using an installed re-identification model for people when there is one (see [find similar](docs/find-similar.md)). The box above the filters takes a plain description ("white van at the gate after 6 pm") and ranks matching objects, using an administrator-selected CLIP-family model on OpenVINO when installed (`NVR_AI_CLIP_MODEL_DIR`) and the attributes named otherwise; time and camera words narrow the search, nothing leaves the server, and unanalysed time is listed (see [natural-language search](docs/natural-language-search.md)). **Boxes** over Playback video (off by default, **B**) draw the stored detections for the shared clock; clicking one follows that object with a fading trail and **[** / **]** jump between its appearances (see [object tracks](docs/playback-object-tracks.md)). **Case files** (Playback > Add to case…, and the Cases list) group clips, marks, notes, alarms, searches and exports for one incident, hold the footage of an open case, record who opened and changed it, and build one evidence package that verifies (see [case files](docs/case-files.md)). **Export footage > Blur** (faces, licence plates; needs installed detection models) finds them in the range, shows what it found for review, lets you keep a subject visible or add regions, and then renders individual camera files with the blurs, recording the review and reviewer in the package without keeping an unblurred copy (see [export redaction](docs/export-redaction.md)). **Backfill** (Settings > Cameras > Recording, off by default) fills outages from the camera's own SD recording over ONVIF Profile G without re-encoding, within a bandwidth limit, resuming after interruptions, marking the footage as backfilled on the timeline and saying "backfill not supported" once for cameras without Profile G (see [edge backfill](docs/edge-backfill.md)). **Remote access** works through a tunnel or proxy you run (Compose overrides for Tailscale, Cloudflare Tunnel and WireGuard): forwarded headers are believed only from `NVR_TRUSTED_PROXIES`, the live video socket checks origins, **Settings > Remote access** shows how you are connected and warns about plain HTTP or no second factor, and a second factor can be required for sessions from outside the local network (see [remote access](docs/remote-access.md)).

Local accounts can add passkeys or an authenticator app with one-time recovery codes; administrators can require them, reset them, and sign-in attempts are rate limited per account and per address (see [passkeys and authenticator apps](docs/second-factors.md)).

Every recording segment is hashed into a signed per-camera chain, so altered, missing or reordered footage can be found from a camera's Health & History tab, and evidence packages carry the chain and public key to verify offline (see [signed footage](docs/signed-footage.md)).

The interface installs as an app on desktops and phones, named and iconed from the site's branding; its service worker keeps only the application shell, never API responses or footage (see [installable app](docs/installable-app.md)).

Every editor saves explicitly. Leaving with unsaved changes asks whether to save, discard or stay, and a refresh never overwrites what you are editing. The interface used to be previewed at `/next/`; those addresses now redirect to the same page at `/`. Keyboard use, screen-reader names, reduced motion and widths from 320 px are covered by the browser suite.

## Health and setup

- `GET /healthz` returns `200` when the app can query its database; Compose uses it as its health check.
- The container runs a supervisor that keeps recording in a separate process from the web interface. A web crash or restart does not interrupt footage writes. Either process is restarted automatically with backoff, and an incident stays active until it is running again. `GET /api/system/status` reports each worker's liveness and restart count. See [architecture](docs/architecture.md).
- `GET /api/setup/status` reports whether initial setup is still required.
- `POST /api/setup/admin` creates the one-time local administrator. Passwords require at least 14 characters, including a letter and a number.
- A local account changes its own password in the account menu under **Security…** (the current password, and the second factor when it has one; the same rules; other sessions end). When nobody can sign in, `python -m app.mfa password USERNAME` on the NVR host sets one: it asks for the password rather than taking it as an argument, ends that account's sessions, leaves its second factors alone and is audited (see [second factors](docs/second-factors.md)).
- An administrator can **disable** any account in Settings › Users & access, which ends its sessions, device sign-ins and alarm notifications and revokes its API tokens; a refused Entra sign-in (role removed) ends the same things (see [access grants](docs/access-grants.md)).
- `GET /api/system/status` requires an authenticated administrator session.
- `POST /api/cameras/test` checks an RTSP/RTSPS video stream with FFprobe.
- Administrators can enable opt-in support diagnostics for 1–24 hours and download a bounded JSON bundle. Capture is off by default. The bundle contains only scan/probe outcomes, aggregate counts, and timings; it excludes camera inventory, names, addresses, stream/service URLs, credentials, sessions, and footage. It is capped at 1,000 events and 7 days.
- `POST /api/cameras` saves the stream URL encrypted and reports tested video capability; credentials and query parameters are omitted from API responses. A camera can be supplied as an `stream_url` or as `camera_ip` with paired optional `camera_username`/`camera_password`, plus an optional `camera_brand`, `device_service_url`, and `onvif_profile_token`.
- `POST /api/cameras/onvif-profiles` returns the ONVIF media profile names/tokens for a camera without exposing stream URLs or credentials. `POST /api/discovery/scan` accepts optional private IPv4 `ip_range` CIDR and reports `scan_mode` and `targets_scanned`.
- `GET /api/cameras/{id}/segments` returns indexed coverage; authenticated media routes serve stored MP4 segments.
- `GET /api/cameras` reports each camera's separate `last_video_at` and `last_footage_write_at` timestamps plus a `recording_health` state. `GET /api/cameras/{id}/coverage` returns the current classification and recent persisted intervals. Coverage is classified as covered, expected idle, failure, or uncertain. Each gap also carries a `reason_code` (camera offline, stream error, disk unavailable, outside schedule, recording disabled, worker restart, no motion or unknown); a weekly coverage report and a nightly self-test are in **Settings › Coverage & self-test** (see [coverage and self-test](docs/coverage-and-self-test.md)). The nightly self-test also checks that the database file is not damaged; if it is, see [recovering from a damaged database](docs/database-recovery.md). How full the disk holding the database is, and which of the NVR's files on it are largest, is in **Settings › General › System status** (a warning from 85%, a failure from 90%; see [the data disk](docs/data-disk.md)). Motion-only idle with healthy video/events is expected idle; stale continuous writes while video remains fresh are surfaced as `write_stalled`.
- Administrators configure weekly group policies and per-camera overrides from the group and camera cards. Schedule JSON uses ISO weekdays (`0=Monday`), local `HH:MM` times, and `motion`, `continuous`, or `disabled` modes. Intervals are start-inclusive/end-exclusive, overnight intervals belong to their start day, and overlaps are rejected. Week schedules use the selected IANA timezone; repeated fall-back wall times apply to both occurrences, while skipped spring-forward wall times do not occur. A schedule supervisor applies changes at most five seconds after a boundary. Cameras without an explicit override inherit their group schedule; removing a camera override restores inheritance.
- Entra OIDC is enabled only when the five `NVR_PUBLIC_URL` and `NVR_OIDC_*` connection values are set and at least one role mapping is configured. The configured public URL must be HTTPS except for localhost development. Register its exact callback URL, `<NVR_PUBLIC_URL>/api/auth/oidc/callback`, as a **Web** redirect URI in the Entra app registration.
- Assign Entra application roles to staff and map their exact role values with `NVR_OIDC_ADMIN_ROLES` and `NVR_OIDC_OPERATOR_ROLES`. Accounts without an explicit mapping are denied. Role mapping is read from the verified ID token; group overage and unassigned accounts do not grant access.
- The OIDC authorization-code flow uses Authlib for discovery, state/nonce validation, ID-token signature and claim validation, and PKCE. Set `NVR_OIDC_SESSION_SECRET` to a long random value and keep it stable across restarts. A provider outage returns a clear sign-in error while the emergency local administrator can still sign in at `/api/auth/login`.
- Operators can list cameras and view indexed footage. Camera configuration, system status, and session administration require an administrator. Administrators can review and terminate active sessions at `/api/admin/sessions`; session lifetimes are capped at 168 hours by `NVR_SESSION_HOURS`.
- Administrators can archive a camera to stop ingest and remove it from live viewing while retaining its identity and indexed footage for historical search and playback. Permanent footage deletion is a separate administrator action that requires the camera to be archived, exact camera-name confirmation, and no active preservation hold, export, or playback lease. The archived camera identity remains after footage deletion. Operators receive `403` for archive or footage-deletion requests. See [console acceptance and operating limits](docs/console-acceptance.md).
- ONVIF WS-Discovery is an explicit administrator action at **Cameras › Add Cameras › Scan camera network**. The default stack uses host networking on Linux, the arrangement validated during deployment testing. Set `NVR_DISCOVERY_INTERFACE` to the camera-network interface IPv4 address when multicast needs a specific source interface. The app binds directly to `NVR_PORT` (8280 by default); no Docker port mapping applies in host mode. Protect the listener with the host firewall or approved gateway.
- Routed camera discovery is available from **Scan range** on the same page. Enter a private IPv4 CIDR for the camera network; the NVR needs an allowed route and firewall access to the camera network, but does not need an interface on that VLAN. The scanner probes common ONVIF ports and is limited to 256 addresses per scan. This is unicast ONVIF probing, so it will not find devices that have ONVIF disabled or use an unsupported port.
- To collect evidence for a discovery issue, start capturing in **Settings › Diagnostics**, run a scan, and download the diagnostics bundle. The bundle deliberately omits IP addresses and device inventory. Do not send camera passwords, RTSP URLs, raw packet captures, or footage.
- Discovery returns review candidates only and never starts recording. Add a camera with separate IP, ONVIF port, brand/type, username, and password fields. The brand selector prioritizes common ONVIF ports for ACTi, Axis, Bosch, Dahua, Hanwha, Hikvision, Reolink, Samsung, and Uniview, then checks other common ports. For cameras with a non-standard ONVIF device-service path, enter its custom URL. **Load stream profiles** lists every ONVIF media profile advertised by the camera (including main, sub, and other profiles); select the desired profile and test the stream before adding. Cameras that do not expose ONVIF media profiles cannot use this flow. Device UUIDs deduplicate repeat WS-Discovery results and link scans to manually added cameras when the UUID is known. Audio capability detection does not mean audio is recorded or playable.
- Administrators can create camera groups, select cameras for bulk group/recording-mode changes, and rotate a camera's saved stream URL. A credential rotation is probed before the encrypted URL is replaced; failures keep the old URL, camera ID, and footage association. Cameras can also be checked and added from only their address and login with **Add Cameras › Quick Add** and **Bulk Add** (the API is `POST /api/cameras/inspect`, then `POST /api/cameras`; see [camera onboarding](docs/camera-onboarding.md)). Bulk CSV onboarding is available from **Add Cameras › CSV Import**: preview the file first; importing then tests each accepted stream and reports every row. Required columns are `name,stream_url`; optional columns are `recording_mode,group_name,onvif_uuid`. Imports are limited to 500 rows per request, return row-level status without echoing stream URLs, and create a camera only after its video probe succeeds. The API exposes `POST /api/cameras/import/preview`, `POST /api/cameras/import/apply`, `POST /api/cameras/bulk-update`, `POST /api/cameras/{id}/credentials`, and `GET /api/camera-groups`.
- Automation uses scoped API tokens. An administrator creates one with `POST /api/admin/api-tokens` (`name`, `scopes`, optional `expires_at`), lists them with `GET /api/admin/api-tokens`, and revokes one with `DELETE /api/admin/api-tokens/{id}`. The secret is returned once at creation, and only a keyed digest is stored. Send it as `Authorization: Bearer <token>`; tokens in query strings or cookies are ignored. Administrators can also create and revoke tokens in **Settings › Users & access**. Scopes are `read` (inventory, status, coverage, events, incidents), `media` (live, segment media, snapshots, frame navigation, and every other picture from a camera: AI track thumbnails and licence-plate pictures), `export` (create, view, cancel, download and verify exports; preserve segments) and `admin` (every administrator operation; implies the others). Other changes, such as personal live views, need a browser session or an `admin` token. A token acts for the administrator who created it and stops working if it is revoked, expires, or its creator is no longer an administrator. Invalid tokens return `401`; a missing scope returns `403` naming the scope. Tokens cannot manage tokens. Creation, revocation and use (at most once a minute per token) are recorded in the audit log. `/openapi.json` (for a signed-in session or a token with the `read` scope) lists the scope each operation requires as `x-required-scope`.
- Weekly recording policy APIs are `GET/PUT/DELETE /api/camera-groups/{id}/schedule` and `GET/PUT/DELETE /api/cameras/{id}/schedule`. An explicit camera schedule overrides its group's policy; removing the override restores inheritance. Operators can see the effective mode and policy source but cannot change schedules.

New cameras default to **Motion** with recording disabled. An administrator must explicitly enable recording. Motion mode uses the camera's ONVIF PullPoint events and keeps a bounded timestamped video buffer; the default is 10 seconds of pre-roll and 30 seconds of post-roll. Overlapping events extend a shared clip and keep their source timestamps and topics. Clips with incomplete startup pre-roll are marked in the event list.

Configure the camera's ONVIF device-service URL and optional credentials on its **Motion** tab. ONVIF credentials are encrypted at rest and are not returned by the API. When enabled, **server motion fallback** starts only after the camera event source becomes unavailable or unsupported. It compares low-resolution grayscale video inside the configured normalized rectangular zones and records the same motion clips. Sensitivity ranges from 1 to 100; an empty zone list means the full frame. It does not use person/vehicle inference and does not switch to continuous recording. The camera's **Health & History** tab reports ONVIF and server detector health separately, including detector failure and recovery.

The software tests include a local ONVIF PullPoint fixture and generated playable footage. Live ONVIF discovery and event delivery on the camera VLAN still need validation after deployment. Continuous mode remains available as an explicit separate policy. FFmpeg remuxes source video without re-encoding into MP4 footage; segment boundaries follow source keyframes. Browser playback depends on the camera codec. H.264/AVC in MP4 is a pragmatic compatibility target; HEVC/H.265 and vendor codecs may not play in every browser. Camera audio remains disabled until an administrator probes support and explicitly enables it. When enabled, recordings use AAC in MP4 and live listening uses MP3; see [camera-audio.md](docs/camera-audio.md) for behavior and browser limitations. FFmpeg and FFprobe are included in the image, and the recorder retries interrupted RTSP/TCP connections.

The application encrypts camera URLs before database storage, keeps the key on a separate Docker volume, suppresses FFmpeg diagnostics that could contain credentials, and passes the URL to the media process over stdin rather than exposing it in process arguments. Protect both volumes and restrict access to the Docker host.

### Upgrades and schema migrations

The database schema is versioned. On startup the application applies any pending migrations in order and records each one in the `schema_migrations` table. An installation created before versioning is recognised, converged onto the baseline schema and stamped as version 1 without changing its records. Before migrating a database that holds data, the application writes an owner-only copy beside it in the data volume (`nvr.sqlite3.pre-migration-v<from>-to-v<to>-<timestamp>`) and keeps the three most recent copies. If a migration fails, startup stops with the failing version and the copy's location; the failed migration's changes are rolled back and it is not recorded.

To upgrade, follow Settings, **Updates**: note the image that is running, set the new version on the image line of `compose.yaml`, then `docker compose pull nvr && docker compose up -d nvr` ([docs/guided-updates.md](docs/guided-updates.md)). With backups enabled, a configuration backup is taken before any migration runs, in addition to the pre-migration copy. The NVR answers nothing, its health check included, until these are done: their time grows with the database's size and the disk's speed (about a minute and a half for a 1.2 GB database on a slow virtual disk), so the container's health check allows five minutes (`start_period: 300s`) before it counts a failure, and the log says how long each step took and when the web interface first answered. Watch `docker compose logs -f nvr` until the health check passes, then confirm **Recording** in the status area reports every expected camera as writing. A browser that still shows the old interface loads the new one on its next reload, and bookmarks to `/next/…` redirect.

Migrations are forward-only. An image older than the database's recorded schema version refuses to start rather than run against a schema it does not understand, so downgrading requires restoring the pre-upgrade copy (or configuration backup) together with the older image. Recordings are not affected by schema migrations.

### Configuration backups and restore

Point `NVR_BACKUP_PASSPHRASE_FILE` at a file containing the passphrase (at least 16 characters; a Docker or Compose secret is best), or set `NVR_BACKUP_PASSPHRASE` itself, to enable encrypted configuration backups. The file is the preferred form: a value in the environment can be seen by anyone who can run `docker inspect`. Either way, only the web and background workers are given it, and no FFmpeg or other program the NVR starts is (#547). Keep a copy of the passphrase off the NVR host. Without it, backups are disabled, the Settings status says so, and nothing is written. A backup contains the database (users, cameras and encrypted camera credentials, groups and policies, saved views, branding, webhooks, and the footage index) and the credential key. It is encrypted with AES-256-GCM using a key derived from the passphrase with scrypt. **Footage is never included**, so protect recordings separately; losing the only recordings disk loses that footage permanently.

The number of cameras the AI analyses is not fixed: it follows what the machine can carry (CPU, AI model time, memory), or can be set by hand: see [docs/ai-capacity.md](docs/ai-capacity.md).

Maintenance windows quiet alerts for cameras (or the whole site) while they are worked on: see [docs/maintenance-windows.md](docs/maintenance-windows.md).

Email alerts go through Microsoft 365 with a Microsoft sign-in (device code) rather than a mail password: see [docs/email-alerts.md](docs/email-alerts.md). `NVR_MS_LOGIN_URL` and `NVR_MS_GRAPH_URL` can point at another Microsoft cloud or a test stand-in.

Backups run daily at 02:17 in the site time zone, before every schema migration, and on demand (**Back up now** in **Settings › Recording & storage**, or `POST /api/backups`; administrators only). They are written to `NVR_BACKUP_PATH` (`/backups` in Compose), and the newest `NVR_BACKUP_KEEP` (default 14) are kept. The backups a standby's sync makes are counted on their own (the newest two are kept), so they never push out the others. Mount `/backups` on a different disk or host than the NVR data. A backup needs free space for one copy of the database on the disk that holds the NVR data (the only unencrypted copy, removed when the backup is done; if the NVR is stopped or killed in the middle, it is removed at the next start, with the half-written backup, and the log says how much room that freed), and for the encrypted backup where backups go; both on one disk need about twice the database size. When there is not enough, the backup is refused before anything is written, the message says how much is needed where, and the backup incident is raised. A restore likewise needs room for one copy of the database where the NVR data is, and is refused before anything changes when there is not. `GET /api/backups` reports backup age, the last success and failure, and the stored files. A failed backup, or no success for 26 hours, raises an incident (`system.failure` webhook) that recovers on the next success.

**Mounting a folder from the host** (another disk for backups, or a recordings disk): the NVR runs as user id `10001` with no privileges, and a folder mounted from the host keeps the host's owner, so give the NVR's user the folder before starting:

```sh
sudo chown -R 10001:10001 /mnt/offsite/nvr-backups
```

At every start the NVR tries each folder it was given (the database's, the secrets', each recordings volume and the backups'). For one it cannot write to, a line in the log names the folder and this command, and an incident is raised; it recovers at a start that can write there. Docker's own named volumes need nothing: they take the image's ownership.

To check that a backup could be restored, without changing anything (safe while the NVR runs), run:

```sh
docker compose exec nvr python -m app.backup verify /backups/<file>.nvrbackup
```

It decrypts the backup with the passphrase, checks every file against its checksum and the database against SQLite's integrity check, prints when the backup was made, its schema version and how many cameras and users it holds, and deletes what it unpacked. It needs the same free space as a restore beside the NVR data, where the one unencrypted copy is made while it checks. Run it now and then on the copies kept off the machine: a backup that cannot be read is found before it is needed.

To restore, stop the NVR, then run the restore command in a one-off container with the same volumes and passphrase:

```sh
docker compose stop nvr
docker compose run --rm nvr python -m app.backup restore /backups/<file>.nvrbackup
docker compose up -d
```

Restore verifies the archive's integrity and the database before replacing anything, and keeps the replaced files beside the originals as `*.before-restore-<timestamp>`. It refuses to run while NVR workers are reporting liveness unless `--force` is given. On the next start, indexed footage whose file no longer exists is marked unavailable and shown as a failure gap rather than as recorded footage. Segments on a storage volume that is not mounted are left alone and checked again on the following start.

Use `docker compose restart` to restart the service. The account remains in the `nvr-data` volume and the health check returns healthy after startup. To intentionally reset the test installation, run `docker compose down -v`; this permanently deletes the local database and any volume data.

## Development

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
python -m unittest discover -s tests -t . -v
uvicorn app.main:app --reload --port 8280
```

The browser interface lives in `web/` (React, TypeScript, Vite) and is served at `/`. The container image builds it in a separate stage; for local work:

```sh
npm ci --prefix web
npm run build --prefix web     # type-checks, then writes app/web_dist, served at /
npm run dev --prefix web       # or a hot-reloading dev server that proxies /api to port 8280
```

Without a build, the API still works and the page answers `503` saying the interface has not been built. Real-browser journeys run with `npm run test:browser` after `npm ci` and the web build. Set `PLAYWRIGHT_CHROMIUM_EXECUTABLE` to use an already-installed Chromium instead of Playwright's download. The browser server receives only file paths for its secrets (`NVR_BROWSER_FIXTURE_PASSWORD_PATH`, `NVR_BACKUP_PASSPHRASE_FILE`); `tests/browser/validate_acceptance_report_privacy.cjs` enforces that list. Run one Playwright invocation at a time: they share the fixture directory.

## Current boundary

This implementation is not yet qualified as a production replacement. Complete every **Post-merge testing required** item in the [rebuild acceptance report](docs/acceptance/rebuild.md) (real cameras and codecs, the Entra tenant, latency on reference hardware, export load, recording health under viewing load, the production volume upgrade) and then the 30-day parallel pilot. No capacity claim beyond the implemented sixteen live video and sixteen live audio slots is made, and no 200-camera certification is claimed. Configure Entra for the target tenant and verify its callback and role assignments before enabling staff sign-in. Configuration backups are encrypted and in-app (see above) but never include footage; protect the recordings volume with the host's approved backup process.
