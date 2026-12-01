# The data disk: how full it is and what the NVR keeps there

The database (`nvr.sqlite3`) lives in the `nvr-data` volume. With the supplied `compose.yaml`, Docker keeps that volume, the `nvr-backups` volume, the container's own files and its logs on the host's **system disk**. On the reporting site that disk filled to 100% (#634). SQLite then failed every write with `disk I/O error`, every worker kept restarting, and the NVR looked damaged when it was only out of room.

This page says what the NVR now shows about that disk, which of its own files can grow there and what limits them.

## Where to look

**Settings › General › System status** shows:

- how full the disk holding the database is. Under 85% it is a plain line. **From 85% it is a warning**, and **from 90% (the site monitor's limit) it is shown as a failure**;
- the NVR's own files on that disk, largest first, by kind (see the table below);
- files left from a recovery, one by one with their sizes. The NVR never deletes these;
- a note that container logs are kept by Docker on the host, not by the NVR.

The same figures are in `GET /api/system/status` under `data_disk` (administrators only): `used_percent`, `state` (`ok`, `warning`, `critical` or `unknown`), `warn_percent` (85), `fail_percent` (90), `message`, and `owned` (the breakdown, measured at most once a minute because it reads folder sizes).

The NVR also says it in its log, so the site monitor sees it: one warning line when the disk passes 85%, an error line when it passes 90%, a reminder every hour while it stays over, and an information line when it comes back under. The line names the NVR's largest use of the disk. This check runs every minute in the background worker and writes nothing to the database, so it still works when the disk is full.

The nightly self-test has a **Data disk** check. It fails at 90% and raises an incident like any other self-test check; at the warning level it passes and says how full the disk is.

## When the disk is full

When less than 64 MB is free, the NVR treats the disk as full:

- the health check (`/healthz`) fails with **Data disk full** instead of "Database damaged" or "Database unavailable";
- an SQLite error that is what a full disk looks like (`disk I/O error`, `database or disk is full`) is logged once, as `THE DATA DISK IS FULL`, then once every five minutes with a count of the lines left out, instead of a traceback on every pass of every loop. It is not recorded as damage;
- if the database really is damaged as well, the damage line adds "The data disk is also full: free space on it first."

What to do: free space on the host's system disk (the list above says which of the NVR's files are largest), then restart the NVR. Do not delete the database, its `-wal` file, or the newest healthy copy. See [database-recovery.md](database-recovery.md) before deleting anything else in the data folder.

## What the NVR keeps there, and the limits

| Kind | Files | Limit |
|---|---|---|
| Database | `nvr.sqlite3`, `-wal`, `-shm` | The write-ahead log is cut back to `NVR_DB_LOG_LIMIT_MB` (128 MB by default) after each nightly check and backup (#493). The database itself grows with what is kept; its largest tables are shown beside it. |
| Copies made before upgrades | `nvr.sqlite3.pre-migration-*`, `nvr.sqlite3.damaged-copy-*` | The newest three, the newest copy at least a day older than those, and one damaged copy. Older ones are removed when a new copy is made. |
| Configuration backups | `nvr-config-*.nvrbackup` in `NVR_BACKUP_PATH` | `NVR_BACKUP_KEEP` (14 by default, 1 to 365), and the two newest made for a failover standby. |
| Temporary work | `.backup-*`, `.restore-*`, `.verify-*`, `.failover-*` beside the database; `*.partial` among the backups; the motion buffer | Removed when the work ends, and at the next start when a process was killed during it. |
| Cold-storage cache | `tier-cache` | `NVR_TIER_CACHE_BYTES` (2 GB by default). |
| Container logs | Kept by Docker on the host | 100 MB with the supplied `compose.yaml` (five files of 20 MB). The NVR writes no log files of its own. |
| Files left from a recovery | `*.damaged`, `*.salvaged`, `*.before-restore-*` | **None: the NVR never removes them.** They are what a person made while recovering, and only that person knows when they are no longer needed. They are listed with their sizes so you can decide. |

## Room kept free when the NVR makes a large file

Before it makes a **copy before an upgrade** or a **configuration backup**, the NVR checks that, once the file is written, at least **5% of the disk, and never less than 256 MB,** would still be free (on a 47 GB disk, about 2.4 GB). If not, it does not start the file, and logs and returns a message saying how much room is needed where:

- a backup is refused (the nightly self-test then reports the backup as stale). The same applies to the configuration a primary sends its failover standby, which is made the same way. Free space, or send backups to another disk with `NVR_BACKUP_PATH`;
- a failover standby's copy of the primary's configuration is refused the same way (#682): the standby's failover status and its sync incident carry the message, and the next sync is tried as usual once there is room;
- an upgrade first removes older copies before upgrades, oldest first, only as far as needed (as before). If there is still not enough room, the NVR does not start, and says so; nothing in the database is changed.

Restoring a backup and checking one (`python -m app.backup restore` and `verify`) are run by a person during a recovery. They keep their older, smaller margin of 64 MB, so that a nearly full disk does not stop a recovery.
