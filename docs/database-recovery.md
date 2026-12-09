# Recovering from a damaged database

The NVR keeps its settings, users, alarms, recording index and history in one SQLite file (`nvr.sqlite3`, in the `nvr-data` volume). Recorded video is in separate files and is not part of it.

## How you find out

- Every page fails with "The NVR's database is damaged" (or, on older versions, "The NVR could not complete the request"), and the log shows `database disk image is malformed` or `file is not a database`.
- The log has the line `THE DATABASE FILE IS DAMAGED` at startup, and an incident **Self-test failed: The database file is damaged** is raised by the nightly self-test (03:41 site time), which reads every page of the file. Running the self-test by hand only probes the file; the full check runs at night because it takes minutes on a large database.

The container's health check (`/healthz`) also fails with "Database damaged" when it cannot open the file and read the start of every table, so `docker compose ps` shows the container as unhealthy. Docker only marks it; it does not restart it.

The probe is light on purpose, so damage deeper in a table passes it. Since #453 the first part of the NVR that meets such damage while running (a worker, a background loop, a request, or the nightly check) records it in `run/database-damaged.json` beside the database. From then on:

- the health check fails, so the container shows as unhealthy, and its output says why (`unhealthy: Database damaged`): `docker inspect --format '{{json .State.Health}}' <container>` shows the last few, which is how a person or a deploy script tells a damaged database from a new version that does not start (#641);
- the log carries one line, `THE DATABASE FILE IS DAMAGED`, from each process that met it, and a short reminder every five minutes, not a traceback on every pass;
- a worker that cannot start because of the damage is tried again every five minutes, not every few seconds. **Recording may be stopped while this lasts**: restore the database as below.

**Lost pages are looked for every five minutes (#455).** The background worker checks the structure of the two busiest tables (cameras and the coverage record) and then as many of the other tables, in turn, as fit in a few seconds, so the whole file is gone over many times a day, not once a night. Damage it finds is logged once, raises the incident **Self-test failed: The database file is damaged** and fails the health check as above.

The record is cleared each time the NVR starts. If the file is still damaged, it is found and recorded again as soon as the damaged part is read.

A busy database ("database is locked") is not damage and is reported differently.

**The files beside the database.** `nvr.sqlite3-wal` is the write-ahead log: recent changes that are not yet in the main file. It is part of the database, so always copy or move it together with `nvr.sqlite3` (and `nvr.sqlite3-shm`). It can grow while a long read is running (the nightly check, a backup) and is brought back to at most 128 MB afterwards (`NVR_DB_LOG_LIMIT_MB`); the nightly self-test logs its size before and after.

## Why it happens

**An old SQLite can do it by itself.** SQLite before 3.51.3 has a fault its authors call the "WAL-reset bug" ([sqlite.org/wal.html](https://sqlite.org/wal.html), section 11): when several processes write one database at the same instant, a saved change can fail to reach the main file. What is left looks like a disk that lost a write: pages of zeros, one table's page holding another table's rows, indexes out of step. The NVR's workers write one database all day, and NVR images built before December 2026 carried SQLite 3.46.1 (Debian 13's), which has the fault. The image now builds its own fixed SQLite, and the first lines of the log at every start name the version: `SQLite 3.55.0`, or `SQLITE ... CAN DAMAGE THE DATABASE` on an installation whose Python uses an older one. If the database was damaged on an older image, upgrade the image before looking further.

Otherwise SQLite files are damaged by what is under them, not by the NVR: a disk or virtual-disk fault, a host crash or power loss, a snapshot, clone or backup of a running VM taken without freezing the guest, a full host volume, or network storage. On Hyper-V, a checkpoint that is left in place makes the VM write to a growing differencing disk, which is slower and riskier than a normal disk. After a recovery, find the cause, or it will happen again.

## What to do

Run these from the folder with the compose file. If Docker says permission denied, put `sudo` in front.

1. **Stop the NVR so nothing writes to the file.**
   ```
   docker compose stop nvr
   ```
   Do not delete anything and do not restart it repeatedly.

2. **See what is in the data volume.** The volume is named after the compose project (`docker volume ls`; for a project called `nvr` it is `nvr_nvr-data`).
   ```
   docker run --rm -v nvr_nvr-data:/data --entrypoint ls ghcr.io/gvsccrc-it/nvr:edge -la /data
   ```
   You should see `nvr.sqlite3` and files named `nvr.sqlite3.pre-migration-vA-to-vB-<time>`. The NVR saves one before every upgrade that changes the database. Configuration backups, if they are turned on, are in the `nvr-backups` volume and anywhere you copy them.

   **Which copies are kept.** The newest three, and beside them the newest copy that is at least a day older than the newest of all, so damage that is found late does not leave only copies made after it. Every new copy is read through once when it is made. A copy that fails that check is renamed `nvr.sqlite3.damaged-copy-...`: it is never one to restore, it is kept (one at most) only because a salvage can use it, and no healthy copy is removed to make way for it. A file that already fails the start-up probe is not copied at all. If an upgrade fails and the container restarts, the later starts use the copy the first one made; they do not make another.

3. **Copy the whole folder somewhere safe before anything else is tried.** Use a folder with enough free space (each copy of a large database is as big as the database).
   ```
   mkdir -p ~/nvr-data-rescue
   docker run --rm -v nvr_nvr-data:/data -v ~/nvr-data-rescue:/rescue --entrypoint cp ghcr.io/gvsccrc-it/nvr:edge -a /data/. /rescue/
   ```

4. **Check each copy, read only.** This changes nothing and takes a few minutes per gigabyte. Each line ends in `['ok']` for a healthy file.
   ```
   docker run --rm -i -v nvr_nvr-data:/data:ro --entrypoint python ghcr.io/gvsccrc-it/nvr:edge - <<'EOF'
   import sqlite3, glob, time
   for f in sorted(glob.glob('/data/nvr.sqlite3*')):
       t = time.time()
       try:
           db = sqlite3.connect(f'file:{f}?mode=ro&immutable=1', uri=True)
           rows = db.execute('PRAGMA quick_check(5)').fetchall()
           print(f, [r[0] for r in rows], round(time.time() - t), 's', flush=True)
       except Exception as e:
           print(f, 'ERROR', e, flush=True)
   EOF
   ```

5. **Put a healthy file in place.** There are two ways. Either way the damaged file is renamed, not deleted, together with its two side files (`-wal` and `-shm`) if they exist: a side file left beside a different database would be applied to it and damage it.

   **5a. Salvage (loses least).** When only a few pages are lost, almost every row of the damaged file still reads. The salvage command writes a new file with every table that reads cleanly copied whole, every readable row of a damaged table, and only the unreadable rows taken from a healthy copy. It opens both files read-only and prints what it did for each table. Replace the copy's name with the newest one that passed step 4.
   ```
   docker run --rm -v nvr_nvr-data:/data --entrypoint python ghcr.io/gvsccrc-it/nvr:edge -m app.db_salvage /data/nvr.sqlite3 /data/nvr.sqlite3.salvaged --fill-from /data/nvr.sqlite3.pre-migration-v56-to-v59-20261110T142411614532Z
   ```
   It ends with "The salvaged file passed its integrity check" and a line for each damaged table: how many rows were read, and how many came from the copy. Rows from the copy are as they were when the copy was made. If it says "Not salvaged", nothing was changed: use 5b. Then put the salvaged file in place:
   ```
   docker run --rm -v nvr_nvr-data:/data --entrypoint sh ghcr.io/gvsccrc-it/nvr:edge -c 'cd /data && for f in nvr.sqlite3 nvr.sqlite3-wal nvr.sqlite3-shm; do [ -e $f ] && mv $f $f.damaged; done; mv nvr.sqlite3.salvaged nvr.sqlite3 && ls -la'
   ```
   On the reporting site this kept all but 29 rows' latest changes where a plain restore would have lost 45 hours of the recording index and settings. (SQLite's own `.recover` does a similar job, but Ubuntu's `sqlite3` is built without it, which is why the NVR carries its own.)

   **5b. Restore the newest healthy copy (simplest).** Everything written after the copy was made is lost. Replace the copy's name with the one from step 2.
   ```
   docker run --rm -v nvr_nvr-data:/data --entrypoint sh ghcr.io/gvsccrc-it/nvr:edge -c 'cd /data && for f in nvr.sqlite3 nvr.sqlite3-wal nvr.sqlite3-shm; do [ -e $f ] && mv $f $f.damaged; done; cp nvr.sqlite3.pre-migration-v56-to-v59-20261110T142411614532Z nvr.sqlite3 && ls -la'
   ```
   Make sure there is room: the NVR takes another full copy when it starts and migrates the restored file.

6. **Start it and watch the log until the workers have started.**
   ```
   docker compose up -d nvr
   docker compose logs -f nvr
   ```
   Sign in and check the cameras, groups, rules and users. After a restore (5b), everything written to the database after the copy was made is gone (settings changes, alarm actions, sessions); after a salvage (5a), only the rows the command reported. Recorded video is not affected either way.

7. **Find the cause** (host disk errors, snapshots or checkpoints, host crashes, storage), turn on configuration backups, and copy them to another machine. A backup on the same disk does not protect against a failed disk. A backup needs free space for one copy of the database on the data disk while it runs; if there is not enough, it is refused with a message saying how much is needed where. Restoring one needs the same room, and is refused before anything changes when there is not.

If every copy is damaged, run the salvage (5a) without `--fill-from`: it keeps every row that still reads and counts the ones that are lost. Keep all the files and ask for help before deleting anything.

**Files left from a recovery take room.** The renamed files (`*.damaged`, `*.salvaged`, `*.before-restore-*`) are each as large as the database, and the NVR never removes them. Settings › General › System status lists them with their sizes. Once the NVR has run well for a few days, and you have a copy elsewhere, delete them yourself. See [data-disk.md](data-disk.md).

**"disk I/O error" may mean a full disk, not damage.** When the disk holding the database is full, SQLite reports `disk I/O error` or `database or disk is full`. The NVR then logs `THE DATA DISK IS FULL` and the health check says "Data disk full". Free space first, restart, and only then check the file for damage.

## Keep the credential key with the data

Camera addresses and passwords, webhook addresses and signing secrets are stored encrypted with a key kept outside the database, in the secrets volume (`NVR_CREDENTIAL_KEY_PATH`, by default `/secrets/credentials.key`). A restored or moved data folder is only readable together with that key: copy and restore the two as a pair.

On a first run, when nothing has been saved yet, the NVR makes this key itself. Once anything encrypted with it is stored (a camera, a webhook, a sign-in key), a missing key file is never replaced: the NVR logs one line beginning `THE CREDENTIAL KEY FILE ... IS MISSING`, raises an incident, and answers any request that needs the key with "The NVR's credential key file is missing" in place of doing it. Recorded footage can still be watched. If you see this: stop the NVR, put the original key file back, and start again; everything reads as before and the incident clears. If a different key file is put in place by mistake, the webhook and heartbeat pages show the affected addresses as "cannot be read" until the right one is back.
