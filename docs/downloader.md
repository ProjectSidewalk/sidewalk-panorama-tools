# Downloader — `DownloadRunner.py`

Fetches the pano list from a Project Sidewalk server, downloads each panorama image, downloads a GSV depth
map for each pano, and appends one row to `log.csv` describing the run. It is the actively maintained tool in
this repo and runs nightly, per city, in production.

A run has two phases:

1. **Image phase** — stitch and save panorama JPEGs. It no longer writes the 8192 px
   [display copy](ops.md#display-copies-of-wide-panoramas) beside a wider panorama: that was switched off on
   2026-09-09 and the reasoning is in that section. Gated by
   [`pano_id_log.csv`](ops.md#resume-ledgers); restricted to labeled panos unless `--all-panos`.
2. **Depth phase** — one metadata request per unresolved pano, saving a `.depth.npz` artifact where Google has
   one. Gated by `depth_log.csv`. Always covers **every** pano, labeled or not. See [Depth maps](depth.md).

Both phases share one `--max-runtime` budget, and `log.csv` gets its row in a `finally` even if the run
crashes — see [Ops](ops.md).

## Install

Python 3.12 on Ubuntu 24.04 is the supported baseline — that is what CI installs and what production runs.
Newer Pythons and other Linux distros work; macOS works for development. No Docker, no root, no FUSE
capabilities.

```bash
git clone https://github.com/ProjectSidewalk/sidewalk-panorama-tools.git
cd sidewalk-panorama-tools
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt -c constraints.txt
pip install --no-deps -r requirements-nodeps.txt -c constraints.txt
```

`-c constraints.txt` installs the exact versions the production box runs and CI tests
([#167](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/167)). The file is that box's
`pip freeze` on Python 3.12, refreshed by the procedure in
[Refreshing `constraints.txt`](ops.md#refreshing-constraintstxt). Leave it off to take the latest release of
everything, which is what a weekly CI job tests, or when a pin has no wheel for your platform or Python. For
example, numpy 2.2.6 and scipy 1.15.3 publish wheels for CPython 3.10 to 3.13 only, so on 3.14 `-c` means building
numpy from source.

**Why two install lines.** `streetlevel` sits alone in `requirements-nodeps.txt` and is installed with
`--no-deps` ([#237](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/237)). It declares
`pyequilib`, which requires `torch`, and a normal install pulls in torch, triton and the `nvidia-*`/`cuda-*`
wheels, none of which anything here imports: master's one-line install measured 4,963 MB of venv, the two lines
about 291 MB. What `streetlevel` does import is listed in `requirements.txt`, from the measurement in
[the #237 report](../reports/2026-11-15-streetlevel-no-deps.md). Two side effects are expected, not faults:
`pip check` exits 1, naming the 7 requirements `streetlevel` declares and never imports, and a later
`pip install` that changes one of `streetlevel`'s requirements prints a red block that starts `ERROR: pip's
dependency resolver does not currently take into account...` and names the same 7, then exits 0. Do not install
what either names: `pyequilib` is the way back to torch ([Deploying](ops.md#deploying) has the check that counts).

Two platform notes:

* **No compiler needed.** The install is wheels on Linux, Windows and macOS for CPython 3.10–3.13, except
  `CoordinatesConverter`, a pure-Python sdist that builds without one. (`pyfrpc`, which needed a compiler off
  Linux, is no longer installed.) Both phases import `streetlevel`: since #74 the image phase reads photometa
  through `streetlevel.streetview.api`, and without it falls back to probing tiles; the depth phase does not run
  and the night reports `depth-unavailable`.
* **At least 2 GB RAM.** A 16384×8192 pano is 384 MB decoded (`16384 × 8192 × 3` bytes), and low-memory
  machines crash on images that size.

## Run it

```bash
python3 DownloadRunner.py <sidewalk-fqdn> <storage-dir> [options]
```

`<sidewalk-fqdn>` looks like `sidewalk-columbus.cs.washington.edu` — visit that URL for the dropdown listing
every publicly deployed city you can pull from. `<storage-dir>` is the root of the pano store; the
[layout under it](ops.md#storage-layout) is created as needed.

```bash
# Everything for Columbus, into a local store
python3 DownloadRunner.py sidewalk-columbus.cs.washington.edu /srv/panos/columbus-oh

# Images only, capped at two hours, from a CSV pano list instead of the API
python3 DownloadRunner.py sidewalk-columbus.cs.washington.edu /srv/panos/columbus-oh \
  --skip-depth --max-runtime 120 -c my-panos.csv
```

## Options

| Flag | What it does |
|---|---|
| `-c <csv>` | Read the pano list from a CSV instead of `/adminapi/panos`. See `samples/` for the shape. |
| `--all-panos` | Download **images** for panos users visited but never labeled. Does not affect depth, which always covers every pano. |
| `--skip-depth` | Skip the depth phase (it is on by default). |
| `--max-runtime MINUTES` | Stop *starting* new downloads and requests after this much wall time. Sized to the nightly cron slot ([#38](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/38)). |
| `--min-depth-runtime MINUTES` | Reserve the tail of `--max-runtime` for depth when depth has unresolved work — a *share* of the budget, so size it against the slot, not the night. Default `0`; the production line passes `6` of its 12-minute `--city-max-runtime` (below), and must stay below it or no images are downloaded. |
| `--max-depth-requests N` | Stop the depth phase after N metadata requests. Useful for throttling the initial backfill. |
| `--depth-block-latch PATH` | Where a refusal from Google is remembered so the next city stands down instead of rediscovering it. Defaults to a file in the system temp directory - local disk, not the store. Moves the latch for **both** phases: the GSV image phase reads it before each photometa request and writes it on a refusal ([#74](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/74)). See [Depth maps](depth.md#being-a-good-citizen-of-googles-servers). |
| `--depth-pace-state PATH` | Where the depth pacer remembers the request interval this host has *earned*, so the next city opens there instead of ramping down from `depth_start_interval` again. Only earned speed is kept — a push-back **from Google** or a refusal (in either phase) resets it, a local failure does not, a phase that made no requests writes nothing, and a day-old file is ignored. The phase holds `<PATH>.lock` while it runs, so a second concurrent phase paces itself from scratch. Defaults to a file beside the *default* block latch; `--depth-block-latch` does not move it. |
| `--width-alarm-latch PATH` | Where this host remembers it has already alarmed on a frame wider than the viewer ceiling (#121). The first run to see one exits 1; later runs find this file and only warn; delete it to re-arm. Defaults to a file in the system temp directory — local disk, because a wider frame is a fact about Google, not one city. See [Operations](ops.md#the-width-tripwire). |
| `--run-summary-file PATH` | Write a small JSON object (`image_stop`, `depth_stop`) naming what stopped each phase. `scrape_queue` passes this and reads it back to decide which cities still have work; nothing else reads it, and without the flag nothing is written. No default, deliberately — a default path would write into whatever CWD cron started in. |
| `--from-store CITY_ID` | Pull already-scraped panoramas for `CITY_ID` from the Project Sidewalk pano store over SFTP instead of downloading them. **The default, without it, is to download from the provider yourself**; this is for collaborators the Project Sidewalk team has issued SFTP credentials — see [below](#pulling-from-the-project-sidewalk-pano-store). Skips the Google depth phase (`--with-depth` pulls stored artifacts instead); Google is never contacted. |
| `--with-depth` | With `--from-store`: also pull the stored `.depth.npz` for every GSV pano lacking one locally. |
| `--sftp-host`, `--sftp-base`, `--sftp-user`, `--sftp-port`, `--sftp-key` | With `--from-store`: the store's connection settings. Each falls back to the matching `PS_SFTP_*` variable; host and base are required. |

Budgets are measured with `time.monotonic()`, never the wall clock, so an NTP step or a DST transition cannot
stretch or shrink a run.

### How the two phases split the budget

`--max-runtime` bounds the *whole run*, and the cron slot doesn't care which phase spends the clock. Because
images run first, a big image backlog — a mapathon influx, which is also exactly when many new panos want
depth — could starve the depth backfill night after night. `--min-depth-runtime` counters that: whenever
`depth_log.csv` shows unresolved work, the image phase stops *starting* new panos at
`max-runtime − min-depth-runtime`.

Three consequences worth knowing:

* **It is a reservation, not a hard floor on depth wall time.** A pano already downloading when the image
  share runs out finishes anyway (eating into the reserved slice), and depth still ends at `--max-runtime` —
  on light nights images finish early and depth gets the slack too.
* **It only applies while depth has work.** Once every GSV pano is resolved in `depth_log.csv`, nothing is
  reserved and the image phase keeps the whole budget.
* **A reservation at or above `--max-runtime` zeroes the image phase.** The run downloads **no images** and
  prints `WARNING: --min-depth-runtime (X) >= --max-runtime (Y); NO images will be downloaded this run`, so a
  misconfigured crontab shows up in the night's message instead of looking like ordinary budget exhaustion.

`--min-depth-runtime` is ignored without `--max-runtime`, and with `--skip-depth`.

## Pre-fetching a city that has no server yet

A city can be scraped before it has a Project Sidewalk deployment, so the imagery is already on hand if it
is deployed later. Give the pano list as a CSV and any placeholder for the host
([#239](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/239)). For a Mapillary city, the
token must be set; without it every Mapillary row is skipped and nothing is downloaded (see
[Imagery sources](#imagery-sources)):

```bash
read -rs MAPILLARY_ACCESS_TOKEN && export MAPILLARY_ACCESS_TOKEN
python3 DownloadRunner.py unused.invalid /srv/panos/sacramento-ca -c pano_list.csv --max-runtime 20
```

With `-c` the host is only printed in the run's opening line; `/adminapi/panos` is never requested. The CSV
needs a `pano_id` and a `source` column. Other columns are those of `/adminapi/panos` (see `samples/`). A CSV
without `has_labels` has every row downloaded, with or without `--all-panos`. A CSV without `width`/`height`
prints a `WARNING` about records with no width/height; for a Mapillary or Panoramax list it is harmless,
since those sources read the size from the image. The depth phase only ever covers GSV panos, so
`--skip-depth` matters only for a GSV list.

**A later nightly scrape resumes from what the pre-fetch leaves**: the ledger rows, the `log.csv` row and
`scrape.log` are the same files a nightly run writes.

| Left by the pre-fetch | What a later nightly run does with it |
|---|---|
| `1` rows in `pano_id_log.csv`, stamped or blank | Skips those panos at zero requests. A blank `fetched_at` means the file was already on disk; its mtime is the only record of when it was fetched ([`fetched_at`](ops.md#fetched_at-and-the-two-row-widths)). |
| `0` rows | Never asks the source for that pano again. For Mapillary those are a 404, or a record that names the image and has no original rendition ([below](#imagery-sources)). |
| Files for panos the server never lists | Left on disk and in the ledger. The cumulative image counts in `log.csv` are seeded from the ledger, so they can exceed that night's corpus ([columns](ops.md#the-logcsv-columns)). |
| Any ledger row at all | The store now has history, so a night on which the server serves an **empty** pano list is booked as the `pano-list-empty` condition and fails under the queue. A fresh store is exempt; a pre-fetched one is not. A new deployment that serves no panos yet will therefore fail its nights until it does. |
| The folder name | Not checked by the runner, but it **must equal the deployment's `city_id`**, because the app reads `<store-root>/<city_id>`. If the id chosen at deployment differs, rename the folder; the ledgers hold pano ids, not paths. |

Four things to know before a long run:

* **Files already on disk are checked before they are ledgered**
  ([#239](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/239)). A `.jpg` the run finds with
  no ledger row was not written by it, so it must be a whole JPEG (a header and an end-of-image marker that
  closes the image, or failing that, a full decode) before it is ledgered `1`. One that is not whole is left
  in place, unledgered, counted as failed, and reported as the `incomplete-on-disk` condition: see
  [Operations](ops.md#a-stored-file-that-is-not-a-whole-jpeg). Files **already ledgered** are never looked at
  again, so a store assembled partly by another tool and already scraped needs the sweep (from the repo root;
  read-only unless `--quarantine`):

  ```bash
  python3 verify_store.py /srv/panos/sacramento-ca --report not-whole.csv
  python3 verify_store.py /srv/panos/sacramento-ca --quarantine /srv/panos-quarantine/sacramento-ca
  ```

  The check proves a whole JPEG, not the original rendition: a complete thumbnail passes.
* **Mapillary stops itself when it is refused** ([#239](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/239)).
  A 429 is retried inside the request up to 5 times on a fixed schedule, about 30 s per pano; Mapillary's
  `Retry-After` header is ignored, because honouring it could hold one request for hours where
  `--max-runtime`, checked only between panos, cannot reach it. Three Mapillary panos in a row refused that
  way, or refused because the token is (the auth error, code 190), stop Mapillary for the rest of the run:
  its remaining panos are left unattempted and unledgered, the run prints
  `WARNING - Mapillary refused N panos in a row` and a summary saying what to check, and exits 1. Nothing is
  ledgered, so the next piece resumes cleanly. Other answers (a 5xx storm, a timeout, a retired image's 400)
  neither count nor reset. Still **run a long list in pieces with `--max-runtime`**: each piece resumes from
  the ledger, so nothing is fetched twice. The loop is serial with no fixed delay, about two requests per
  Mapillary pano (#239's Sacramento run measured about 0.5 s per pano). Between pieces, read field 20 of the
  piece's `log.csv` row: the attempts that raised. It is blank for a piece that was stopped before the image
  phase finished; read that piece's `Failed to download pano` lines in `scrape.log` instead. (The `failed`
  figure on stdout starts from the ledger's `0` rows, so it is not that run's alone.) A handful is normal;
  ids Mapillary no longer has answer 400 and are asked again on every run. If most of a piece raised, read
  `scrape.log` before running again.
* **The exit code says less than it does under the queue.** A standalone run exits 1 when a source breaker
  trips, on the first frame wider than the viewer ceiling that this host has seen, or on an uncaught error
  such as a CSV with no `pano_id` column. It exits 2 on a usage error and 143 on `SIGTERM` (a Ctrl-C is a `KeyboardInterrupt`; the
  `log.csv` row is written either way). The run
  conditions, among them "every attempt raised" and `mapillary-token-missing`, are `WARNING` lines and
  entries in `--run-summary-file`; only `scrape_queue.py` turns them into an exit code. Read the output, or
  pass `--run-summary-file`.
* **Permissions are the copy's to set.** Folders the runner creates are `775` and never chmod'ed, so they
  keep their parent's setgid ([on the store](ops.md#folder-permissions-on-the-store)); ledgers are `664`. A
  `log.csv` or log it creates gets group write added to whatever the umask left; one that already existed
  keeps its modes, and a copy carries the source's.

**Copying the folder to the lab pano store** is enough as it is, because the ledgers hold no paths, host or
city names. Preserve modification times, since for every blank-stamp row the mtime is the only fetch
record; never overwrite at the destination, because
[the store is an archive](ops.md#the-store-is-an-archive-not-a-cache); and set modes for the account the
app and the scraper run as rather than copying the source's. For example
`rsync -rtp --ignore-existing --chmod=D2775,F664 sacramento-ca/ <store-root>/sacramento-ca/`; without
`-p` rsync applies the receiver's umask instead and the `--chmod` has no effect. If the city
folder already exists on the store, copy the image files only and leave its ledgers alone: the next nightly
run finds each new file on disk and ledgers it at zero requests, but only for panos the server lists,
that are selected (labelled, or `--all-panos`), and that have no `0` row there already. Jon or Mikey write
the store, not an agent.

## Pulling from the Project Sidewalk pano store

**The default is to download from the imagery provider yourself** — everything above. `--from-store CITY_ID`
is an alternative for collaborators with a working relationship with the Project Sidewalk team, who issue the
SFTP credentials it needs. How to obtain them is not documented in this repo; ask the team. It copies
panoramas the nightly scrape has already stored instead of fetching them again
([#30](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/30)).

What it does, and what stays the same:

* **The same pano list and the same selection** — `/adminapi/panos` or `-c`, narrowed by `--all-panos`
  exactly as a scrape is. The Mapillary token is not needed: the store already has the bytes.
* **The same ledger and the same `log.csv` row**, so a multi-night pull resumes like a scrape does, and
  `--max-runtime` works unchanged.
* **Nothing is requested from Google, Mapillary or Panoramax.** The depth phase is skipped; `--with-depth`
  pulls the stored `.depth.npz` artifacts instead.
* Panos are copied **100 per `sftp` session** (`BATCH_SIZE` in `downloaders/store_sftp.py`; lower it on a slow
  link). `--max-runtime` is checked between sessions, never inside one, so a session in flight can overrun the
  budget by up to one batch.
* Every file is **verified before it is renamed into place** — a JPEG must have a readable header *and* an
  end-of-image marker that closes its image data, a `.npz` must be a complete zip — because a saved file is the
  next run's resume marker. A transfer cut short leaves nothing behind. A JPEG may carry up to 64 KB after its
  end-of-image marker (a camera trailer on a Mapillary or Panoramax original); more than that is refused, and
  retried each night, with a `truncated` line in `scrape.log` naming it.
* **Tested with the OpenSSH `sftp` on Linux and macOS** — the batch's quoting follows OpenSSH's parser, and
  the suite drives the real client where one is installed. On Windows, run it from WSL.

### Settings

The same variables the [log analyzer](log-analyzer.md#connection-settings) reads, so one set serves both.
Each has a matching flag, and a flag beats its variable.

| Variable | Flag | |
|---|---|---|
| `PS_SFTP_HOST` | `--sftp-host` | **Required.** The store host. |
| `PS_SFTP_BASE` | `--sftp-base` | **Required.** The store root; the city's panos are under `<base>/<CITY_ID>/`. |
| `PS_SFTP_USER` | `--sftp-user` | Optional; otherwise `~/.ssh/config` decides. |
| `PS_SFTP_PORT` | `--sftp-port` | Optional. |
| `PS_SFTP_KEY` | `--sftp-key` | Optional private key path (`~` is expanded). |

`CITY_ID` is the city's folder on the store — `seattle-wa`, `cdmx` — the same id `scrape_queue`'s manifest and
`log_analyzer/cities.csv` carry. It has **no default** and is never derived from the server name, because
nothing maps one to the other: `seattle-wa` is served by `sidewalk-sea`.

```bash
# Seattle's labelled panoramas, from the store, into a local directory
export PS_SFTP_HOST=... PS_SFTP_BASE=...
python3 DownloadRunner.py sidewalk-sea.cs.washington.edu ./seattle --from-store seattle-wa

# Every visited panorama, not only the labelled ones; settings as flags, capped at two hours
python3 DownloadRunner.py sidewalk-sea.cs.washington.edu ./seattle --from-store seattle-wa \
    --all-panos --max-runtime 120 --sftp-host ... --sftp-base ... --sftp-key ~/.ssh/ps_store

# The stored depth artifacts too - for every GSV panorama in the list, with or without --all-panos
python3 DownloadRunner.py sidewalk-sea.cs.washington.edu ./seattle --from-store seattle-wa --with-depth
```

### What the ledger learns

**Only `1` rows.** A pulled panorama, and one already on disk, is ledgered `1` with a blank `fetched_at` —
the provider was not contacted, and when it last was is not something the pull knows. A panorama the store
does not hold *tonight* is counted in `log.csv` field 9 and left **without a row**: the scrape may add it
tomorrow, so its absence is never a verdict, and the next pull tries again. The run's closing line says how
many that was.

**What is still missing** after a pull is the pano list (`/adminapi/panos`, or your `-c` CSV) minus the ids
in `pano_id_log.csv`: absent panoramas have no row, so they are exactly the difference, and they are what the
next run asks the store for again. For tonight's alone, `grep 'absent; not ledgered' scrape.log` names each one
(`scrape.log` rotates at 10 MB × 3, so the ledger difference is the durable answer).

Existing `0` rows — from an earlier scrape of your own — are honoured like any other row, so those panoramas
are not asked of the store. Deleting them is the lever, as it is for a scrape
([Resume ledgers](ops.md#resume-ledgers)).

`--with-depth` writes **nothing** to `depth_log.csv`. A later scrape's depth phase finds each pulled artifact
on disk and ledgers it `saved` without a request. The depth pass covers every GSV panorama in the list that
lacks a local artifact — not only tonight's images, and **whether or not `--all-panos` is given**, the depth
phase's own view of the corpus — so it can be run after an image-only pull, and on a labelled-only pull it
still fetches depth for the unlabelled panoramas too (several times more sessions). An artifact
the store does not have (Google had no depth for that panorama) is counted in field 14, which is [not an alert
signal](ops.md#the-depth-failure-count-is-not-an-alert-signal).

### When it goes wrong

* **A wrong city id or base** fails the first session on its first line — the batch opens with a `cd` into the
  city's folder precisely so this is loud — rather than every panorama reading as absent. The run prints a
  `STOREPULL: WARNING` line, stops, writes its `log.csv` row and **exits 1**.
* **Any other failed session** — a missing key, a passphrase-protected key without an agent, the host
  unreachable — does the same. `sftp` runs with `BatchMode=yes`, so it fails in about a second instead of
  waiting on a prompt nothing can answer. The panoramas it did not reach are not counted and retry next run.
* **A file that arrives incomplete or unreadable** is discarded, counted as failed, and retried next run; a
  `STOREPULL: WARNING - N pano(s) arrived incomplete or unreadable` line says how many.
* **A file that verified but could not be placed** means *local* storage trouble — a full disk, a dropped
  mount — which a retry will not fix. A `STOREPULL: WARNING - N pano(s) verified but could not be placed on
  local storage; ... a retry will not fix it: check local disk space and the mount` line says so
  (`STOREDEPTH:` for depth artifacts); the run still exits 0, so read it. Nothing is ledgered, so once the
  disk or mount is fixed the next run pulls them.
* **A changed host key is refused** (`StrictHostKeyChecking=accept-new`: an unknown host is trusted once).
* `sftp`'s error output is summarised and redacted before it reaches stdout or `scrape.log`; raw error output
  is never logged. **Redacted:** the host, user and key path you configured, wherever they appear, and the port you
  configured as a whole word (so `PS_SFTP_PORT=22` leaves a pano id like `ab22xy` alone); what
  `ssh -G <host>` says an `~/.ssh/config` alias resolves to (its `HostName`, `User` and `Port`, as whole
  words), when `ssh` is installed; and, by pattern, `port N`, `[host]:N`, IPv4 and IPv6 literals, and any
  `name@`. **Not redacted:** a host name `ssh` prints that neither your settings nor `ssh -G` name (a
  `ProxyJump` hop, say), and file paths other than the key. Check a summary before pasting it anywhere public.
* `--skip-depth`, `--min-depth-runtime`, `--max-depth-requests`, `--depth-block-latch` and
  `--depth-pace-state` have no effect in this mode and each prints a warning saying so.
* A `.part` file is a transfer in progress; one left by a killed run is removed before that panorama is
  next requested, and is safe to delete by hand.
* A pano id outside `[A-Za-z0-9_-]` cannot be written into an `sftp` batch safely; it is skipped, counted as
  failed and logged. No id any of the three imagery sources issues falls outside it.

It never pulls the store's `log.csv`, its ledgers, `scrape.log`, or `.w8192.jpg`
[display copies](ops.md#display-copies-of-wide-panoramas), and it never writes to the store.

## Nightly deployment

The fleet runs as **one queue, from one crontab line**, on a box whose clock is set to Seattle's timezone.
`scrape_queue.py` walks
a manifest of cities and starts the next one as soon as the previous one exits — and then, while the window
has a slot left, runs the cities that ran out of budget again ([extra passes](#extra-passes)).

The line in production (the queue since 2026-09-06; depth on; 52 cities × 12 minutes inside an 11.5-hour window
that ends 06:30 Pacific), wrapped in [`cron_notify.py`](ops.md#hearing-about-a-bad-night) because the host
cannot send mail:

```cron
# No CRON_TZ: this cron ignores it (see below). The box timezone IS the schedule.
SHELL=/bin/bash
BASH_ENV=/home/ubuntu/.scraper.env

0 19 * * *  /srv/sidewalk-panorama-tools/.venv/bin/python \
              /srv/sidewalk-panorama-tools/cron_notify.py --name scrape-queue --only-on-failure \
              --log /home/ubuntu/cron_notify.log \
              --sink 'aws sns publish --region us-west-2 --topic-arn <arn> --subject "$NOTIFY_SUBJECT" --message file://$NOTIFY_BODY_FILE' \
              -- /srv/sidewalk-panorama-tools/.venv/bin/python \
              /srv/sidewalk-panorama-tools/scrape_queue.py \
              --cities /etc/sidewalk/cities.csv --store-root /mnt/panostore \
              --max-runtime 690 --city-max-runtime 12 \
              -- --all-panos --min-depth-runtime 6 \
              ; if [ -n "$(find /home/ubuntu/cron_notify.log -mmin -10 2>/dev/null)" ]; then \
              aws cloudwatch put-metric-data --region us-west-2 --namespace SidewalkPanoramaTools \
              --metric-name QueueHeartbeat --value 1 --unit Count >> /home/ubuntu/heartbeat.log 2>&1 \
              && echo "$(date -Is) heartbeat published" >> /home/ubuntu/heartbeat.log \
              || echo "$(date -Is) heartbeat FAILED" >> /home/ubuntu/heartbeat.log; \
              else echo "$(date -Is) heartbeat withheld: cron_notify.log not written" >> /home/ubuntu/heartbeat.log; fi
```

The tail after the `;` is the [dead-man switch](ops.md#hearing-about-a-night-that-never-ran)
([#167](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/167)). It publishes a CloudWatch
heartbeat whenever `cron_notify` has run to the end, whatever the queue's exit code. It is withheld when the
wrapper did not write its log line, because a broken wrapper is the one failure nothing else reports. An alarm
fires when no heartbeat has arrived for about 36 hours. The backslashes here are only for display: cron has no line continuation, so on the box
this is one line.

`--min-depth-runtime` stays below the per-city cap deliberately: at or above it the runner downloads no
images at all. To stop the depth backfill without touching anything else, add `--skip-depth` after the
queue's `--` (the second one; the first ends the wrapper's own arguments).

**The wrapper is cron's mail rule with the delivery made pluggable.** It runs the queue, streams its stdout and
stderr through, and when the queue exits hands the capture to `--sink` — by default whenever there was any
output, cron's rule; with `--only-on-failure`, production's choice, only on a nonzero exit — with the exit
code, a one-line subject and a file path in the environment. The exit code cron sees is the queue's own. What the sink is (SNS, on the production host), what the wrapper does when the
sink fails, how it cuts a backlog night's output to fit, and how to verify a change to it are in
[Hearing about a bad night](ops.md#hearing-about-a-bad-night).

**The timezone lives in the box, not in the crontab.** The first version of this line carried
`CRON_TZ=America/Los_Angeles`, which is how cronie (Fedora/RHEL) pins a schedule to a zone — and Ubuntu
ships Debian's cron, which silently ignores it. Measured 2026-09-17: eleven nights of
`queue starting` at `19:00:01` in a `scrape_queue.log` stamped in the box's then-UTC local time, i.e. **noon
Pacific**, the working day the queue exists to stay out of
([#101](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/101)). The fix is
`timedatectl set-timezone America/Los_Angeles` on the box plus a cron restart (`KillMode=process`, so a running
queue survives it): cron schedules in the system's local time, so `0 19` is 19:00 Pacific and follows DST.
Nothing the scraper writes depends on the box's zone — `log.csv` column 1, `pano_id_log.csv`'s `fetched_at` and
the pacer's state file all carry their offset or are epoch values (that was the point of #101's timestamp change)
— but `scrape_queue.log` stamps are the box's local time with **no offset**, so the switch is invisible in the
file: `queue starting` reads `19:00:01` on both sides of it, and a reader has to know that stamps written
before the switch are UTC and those after are Pacific, seven hours apart in real time. Do not go looking for a step
between the two eras; there is none to find, which is exactly how eleven nights at noon went unnoticed. Do not
put `CRON_TZ` back: it reads as a fix and is not one. A systemd timer would pin the zone for real — it goes
*inside* the calendar spec, `OnCalendar=*-*-* 19:00 America/Los_Angeles`, there is no `Timezone=` directive —
but this is one line, and cron's any-output rule — which [`cron_notify.py`](ops.md#hearing-about-a-bad-night)
keeps, on a host that cannot mail — comes for free, where a timer needs an `OnFailure=` unit.

**Why a queue rather than 53 slots**
([#101](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/101)). The old shape was one line
per city, staggered every 15–30 minutes across the whole UTC day. Each city took the next free slot at
onboarding and the ring wrapped, so **32 of 53 cities ran between 07:00 and 19:00 Pacific** — the working day
on the hosts the runs actually load, which are the pano store and the app servers, both in Seattle whatever
timezone the city itself is in. The fleet's measured work is ~16 minutes a day in steady state, so the whole
ring fits comfortably in one night; the cases that are *not* steady state — a newly-onboarded city, a depth
backfill, a large new batch of labels — are exactly the ones you do not want landing mid-afternoon. A queue
also serialises **by construction**, which is what the stagger was for, and cannot develop the gaps and
collisions that 53 hand-picked slot numbers do as cities come and go.

**Pin a real timezone, not an offset.** `America/Los_Angeles`, not `UTC-7`: the point is to follow DST rather
than re-derive the hour by hand twice a year. Not per-city local time either — Project Sidewalk is global and
there is no shared night, but the load is not in the city.

### The manifest

Two required columns, `city_id` and `fqdn`:

```csv
city_id,fqdn
seattle-wa,sidewalk-sea.cs.washington.edu
columbus-oh,sidewalk-columbus.cs.washington.edu
#richmond-va,sidewalk-richmond.cs.washington.edu
```

* Each city is scraped into `<store-root>/<city_id>`, **and `city_id` must be the app's own id** — the one
  `https://<fqdn>/v3/api/cities` reports for it — because that is the directory the app reads: it cuts
  AI-label crops from `<pano.images.directory>/<city-id>/…` with its own configured id
  (SidewalkWebpage's `MediaDirs.cityDir`). A row under any other name scrapes into a directory the app never
  looks at, which looks exactly like the city never having been scraped. Bayonne's row read `bayonne` for one
  afternoon; the app calls itself `bayonne-fr`.
* **The fqdn cannot be derived from the city_id** — `seattle-wa` is served by `sidewalk-sea`, `columbus-oh` by
  `sidewalk-columbus` — so the two travel together. Both halves come from `/v3/api/cities`.
* **A row whose `city_id` starts with `#` is skipped**, which is how a city is taken out for a night now that
  it has no crontab line of its own to comment out. It is also the only way to say "known, and deliberately
  not scraped here" — a city with no row at all, public or private, fails every night for ever, by design.
  Keep both columns on it: the cross-check below credits a disabled row as a decision only while its fqdn is
  the city's host — or, where the roster gives no host to match (every private city), while it is *shaped*
  like one and is not another roster city's host — so `#laurens-ia,` with the fqdn dropped is a gap, not a
  decision.
* `--cities` has no default on purpose: which cities a host scrapes is a deployment fact, and a wrong default
  would quietly scrape the wrong fleet. There is a worked example at
  [`samples/scrape_queue_cities.csv`](../samples/scrape_queue_cities.csv); the real one lives on the host,
  next to the crontab.

To generate it from the per-city crontab it replaces:

```bash
{ echo 'city_id,fqdn'
  crontab -l | grep -oP 'DownloadRunner\.py \K\S+ \S+' \
    | sed -E 's#(\S+) .*/([^/ ]+)$#\2,\1#' | sort
} > /etc/sidewalk/cities.csv
```

#### The manifest is cross-checked against the fleet

`laurens-ia` and `bayonne-fr` launched on 2026-09-11 and neither got a row. The queue ran green — 53/53 ok,
six nights running — because a city the manifest does not name does not exist to it, until the auto-labeler's
first Laurens labels showed blank Gallery cards
([SidewalkWebpage#5390](https://github.com/ProjectSidewalk/SidewalkWebpage/issues/5390); the app cuts those
crops from what this scraper stores). The manifest stays explicit — a default that scrapes the wrong fleet is
worse — so the omission is made loud instead
([#130](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/130)).

Every deployment serves `GET /v3/api/cities`, the same list of every city from every host: `city_id`, `url`
(`https://<fqdn>`, or `null` for a private city) and `visibility`. After the fleet has run, the queue asks
the first manifest host that will answer — the ones whose city ran ok tonight first, most recent first, at
most three — and names every city whose `city_id` has no row, **private ones included**
([#143](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/143); the check was public-only
until 2026-09-19, and 20 of the 59 deployments are private). The request carries `utm_source=team`, so the
app's admin API Analytics page counts it as our own use
([#268](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/268)). The report takes one of
three shapes:

```
[queue] cities missing from the manifest: laurens-ia (sidewalk-laurens.cs.washington.edu), bayonne-fr (sidewalk-bayonne.cs.washington.edu; the manifest calls it 'bayonne', the app reads <store-root>/bayonne-fr), zurich (private; url not published)
[queue]   add one city_id,fqdn row per city - city_id must be the app's own id, because that is the directory it reads; a '#city_id,fqdn' row records one that is deliberately not scraped here
[queue] 54/54 cities ok, 0 failed, 0 timed out, 0 not reached, 3 cities missing from the manifest; 610.2 min total
[queue] manifest checked against 39 public and 20 private cities (roster from sidewalk-sea.cs.washington.edu)
```
```
[queue] 54/54 cities ok, 0 failed, 0 timed out, 0 not reached; 610.2 min total
[queue] manifest checked against 39 public and 20 private cities (roster from sidewalk-sea.cs.washington.edu)
```
```
[queue] ERROR: manifest not cross-checked - no roster from sidewalk-sea.cs.washington.edu (timed out), sidewalk-columbus.cs.washington.edu (HTTP 502), sidewalk-cdmx.cs.washington.edu (not JSON) (3 of 54 hosts tried)
[queue] 54/54 cities ok, 0 failed, 0 timed out, 0 not reached, manifest not cross-checked; 610.2 min total
```

The first fails the night: a missing row is the silent failure this exists to catch, and the exit code is the
one unattended alarm. So does the third, deliberately — the hosts asked have just served `/adminapi/panos`, so
three of them not serving the roster is a broken check (an API rename, a proxy in the box's environment, a
moved endpoint) rather than weather, and a check that is quietly skipped every night is worse than none. Both
failure shapes sit above the totals with the other things that went wrong, and the totals line carries the
count or says the check did not run, so "54/54 ok" is never printed above an exit 1 the runs did not earn.
(Until 2026-09-18 the third shape's line came *last*, under a clean totals line and every extra-pass line.)
The attempts are also narrated in `scrape_queue.log` at INFO as they happen, so a check sitting in a 30 s
timeout does not read, in the log, like a queue that died before its summary.

Only the measured shape is read as a roster (a JSON object whose `cities` list carries a string `city_id` and a
`public`/`private` visibility on every entry, with at least one public city); anything else a host sends — an
error envelope, a proxy's HTML — counts as that host not answering. The GET ignores `HTTP(S)_PROXY` from the
environment for the same reason `DownloadRunner`'s session does. A `#`-disabled row counts as a decision
rather than a gap, but only while it still names the city's host: `csv` splits a prose comment on its commas
too, so `# laurens-ia, bayonne-fr launched 2026-09-11` reads as a row for `laurens-ia`, and crediting the id
alone would have silenced the very city the check exists for.

A private city's roster entry carries `url: null` — the app withholds it deliberately — so there is no host to
match and the check names it by id: `zurich (private; url not published)`. That is also why the private
deployments that are never scraped here (study and scratch instances such as `validation-study` and
`crowdstudy`) each need a `#` row once: the manifest, not the code, records that decision, and without the
row the city fails every night. Where the roster gives no host to match — every private city, and any public
one whose `url` the app left null or unparseable — the row is credited while its second column is shaped like
a hostname (labels and dots, nothing else) — weaker evidence than a host match, and the strongest there is;
the prose-comment shape and an empty column both fail it. The residual is a comment of the exact form
`# zurich, ops.md`: a live private id before the comma and a single dotted token after it would read as a
decision, so do not start a comment with a city id and a comma.
`--dry-run` on the current manifest lists exactly which rows are still needed. A shared secret that would make the app publish the private urls was
considered and is not worth building: it would buy the hint text, not the detection.

`--dry-run` runs the same check, so a hand-run before a launch answers "is everything wired?" without waiting
for the night: a gap exits 1 there too; a roster nobody serves is only a WARNING on a dry run (the same line,
with that word in place of ERROR, and exit 0), since that is someone at a keyboard, possibly offline, reading
the plan. Offline, a dry run now waits up to 3 × 30 s before saying so. Hosts are asked once each: a manifest
with several rows on one host does not spend the whole cap on it.

### Options that matter in production

| flag | what it does |
|---|---|
| `--max-runtime` | The **window**. Stops *starting* new cities once spent; a city already running is never interrupted. Size it to the night, not to the work. |
| `--city-max-runtime` | Passed to each city as `DownloadRunner`'s own `--max-runtime`, then hard-killed `--kill-grace` minutes later (default 5). **Always set it** — without it one hung city holds the whole queue open, which is the head-of-line cost of serialising. |
| `--only CITY_ID` | Re-run one city through the same machinery — the lock, the budgets, the summary — rather than by hand. Repeatable. |
| `--no-rotate` | Keep manifest order. By default the starting point rotates daily, so a night that truncates does not always drop the same tail cities. |
| `--single-pass` | Run every city once and leave the rest of the window unused — today's behaviour before [extra passes](#extra-passes). `--only` implies it. |
| `--dry-run` | Print the order and the exact command per city, then run the [manifest cross-check](#the-manifest-is-cross-checked-against-the-fleet). Takes no lock, so it is safe to run while the queue is running. Warns (without changing its exit code) when the [store marker](ops.md#the-store-marker) is missing, and when the cities' interpreter (`--python`) cannot import `streetlevel` — skipped when `--skip-depth` is passed through. |
| `-- ...` | Everything after `--` is passed to every city verbatim. |

**Exit codes**, since the exit is the alert: it is the subject line of the night's message
([Hearing about a bad night](ops.md#hearing-about-a-bad-night)), and it is the code cron sees: `0` every city ran and succeeded and the
manifest names every city, `1` something failed, timed out, **was never reached**, **a city has no manifest
row** (private or public), no host would serve the roster to check that, or **a city reported a
[condition](#a-city-can-finish-ok-and-still-fail-the-night)** or was not started because the store marker
had gone (`store_missing`, a mount that dropped mid-night), `2` usage, `3` another queue run holds the lock,
`5` **the store marker `<store-root>/.pano-store` is missing at startup** — nothing ran and nothing was
written ([ops: the store marker](ops.md#the-store-marker)). A city the window did not reach counts as a failure deliberately — a fleet quietly completing 40 of 53
cities a night is the silent failure this design exists to surface. If a night's truncation is expected and
accepted, the window is the wrong size.

#### A city can finish ok and still fail the night

Some nights the runner itself would call a failure end in an ordinary exit 0: Google refused the depth phase,
the depth ledger could not be read, every Mapillary pano was dropped for want of a token. Production delivers
only nonzero exits ([`cron_notify.py --only-on-failure`](ops.md#hearing-about-a-bad-night)), so until
[#161](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/161) those nights reached nobody.

Each such shape is now a **condition**: the runner records it in the run summary the queue already reads
(`--run-summary-file`, [below](#extra-passes)), as `{"code": ..., "detail": ...}` in a `conditions` list that
is always present, empty on a clean run. A condition does **not** change the city's outcome — it stays `ok`,
keeps its place in the `N/M cities ok` count and its eligibility for an extra pass — but **any condition fails
the night**. The runner's own exit code is unchanged. The city's line in the night's narrative carries them:

```
[queue] bravo-bb: ok (exit 0) in 11.9 min; conditions: depth-refused
```

A code the queue does not know is kept and still fails the night, so a runner newer than its queue cannot be
silenced by it.

| code | what happened | where to read more |
|---|---|---|
| `depth-refused` | Google refused this run's depth requests; the 6 h block latch was written | [ops: depth stands down](ops.md#when-the-depth-phase-stands-itself-down) |
| `depth-stood-down` | A live latch at depth-phase start; the depth phase made no request. The refusal behind it is another run's, or this run's own image phase (a photometa refusal, or a push-back trip, which also exits the city 1). GSV images are not stood down by a latch, only put on probation | [ops: depth stands down](ops.md#when-the-depth-phase-stands-itself-down) |
| `depth-breaker` | 25 consecutive depth failures, or at least 5 network failures in a row when a budget stopped the phase (`ended_on_budget` in the detail, #177); the detail breaks them down by class | [ops: depth stands down](ops.md#when-the-depth-phase-stands-itself-down) |
| `depth-ledger-unusable` | `depth_log.csv` could not be read, parsed or written; depth sat the run out (the image phase is unaffected) | [ops: depth stands down](ops.md#when-the-depth-phase-stands-itself-down) |
| `depth-unavailable` | `streetlevel` is not importable in the runner's interpreter | [ops: deploying](ops.md#deploying) |
| `mapillary-token-missing` | Mapillary panos were skipped because `MAPILLARY_ACCESS_TOKEN` is not set; the detail is the count | [Imagery sources](#imagery-sources) |
| `unsupported-source` | Panos whose `source` this runner does not know were skipped (the Panoramax shape before #110) | [Imagery sources](#imagery-sources) |
| `images-no-success` | No image attempt this run was answered, and either at least `IMAGE_NO_SUCCESS_MIN_RAISED` (10) raised or the phase's budget ran out with only raises behind it *and* those raises took at least `IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS` (60 s) each on average (a blackholed network takes ~3.5 min per raise; a mature city's few slow perennial raisers filling the share are not an outage) — the network, the store, or a bug. Old `downloaded=0` rows in the ledger are not attempts and do not count, and a GSV [frame disagreement](ops.md#a-gsv-pano-refused-for-a-frame-disagreement) is Google answering, so it counts as an answer although it is not ledgered. The one exception is a pano photometa reports "not found" while the tile probe sees imagery (#184): that raises `FrameUnknownError`, so it counts as a raise although Google answered twice; any live or retired pano in the same phase clears the condition, so it fires on that alone only in a city whose every dimensionless pano is in that state. A GSV push-back (a refused tile, [#162](ops.md#when-google-pushes-back-on-the-image-phase)) counts as a raise; a push-back *trip* records `image_stop: blocked`, which the budget arm does not read as a budget stop, and already fails the city through its own exit 1. The count arm still applies: ten raises with nothing answered, refusals included, are reported alongside a trip that follows them. The duration gate is the *mean*, so one slow raise among fast ones does not pass it. A [photosphere](#a-gsv-user-photosphere-caos-id) the photo host answers with a 4xx or an unusable 200 (`gsv.is_photo_host_answer`) is **set aside**, counted neither as a raise nor as an answer, though `log.csv` field 20 still counts it: it says nothing about whether the run could download, and seattle-wa's 13 perennial 404s failed every night from 2026-11-07 until it did; counting it as an answer would let one perennial 404 mask an outage of the city's other panos. The detail reads `N attempts raised, 0 answered, S s per raise` on both arms (with `(M photo-host answer(s) set aside)` appended when there were any), so the queue's summary line carries the duration the thresholds are sized against. Each raise's own duration is also on its `scrape.log` ERROR line, as an `(after S s)` suffix (#178 step 1, from the deploy of #229; after that deploy a frame disagreement's line carries none, being an answer, and before it no line does), so the thresholds can be sized from nights the condition did not fire — the recipe is in [Routine checks](ops.md#routine-checks) | the errors in the city's `scrape.log` |
| `frame-disagreement` | One or more GSV panos were refused for a [frame disagreement](ops.md#a-gsv-pano-refused-for-a-frame-disagreement) ([#185](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/185)): the app's `width`/`height` is not a frame Google serves. No floor: none of the 651 panos in the 2026-08-09 census disagreed, so one is news. The detail reads `N pano(s) refused; first: <that refusal's text>`, and the run summary carries the count as `frame_refusals` (written only when nonzero). Counted by exception type at the image loop's catch site, so every refusal arm (photometa, the tile probe) shares one counter | [ops: frame disagreement](ops.md#a-gsv-pano-refused-for-a-frame-disagreement) |
| `edge-band` | One or more GSV stitches were **saved** with an exact-black band deeper than `EDGE_BAND_MAX_FRACTION` (5% of the frame) along the bottom or right edge ([#179](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/179)). The pano is on the store and ledgered `downloaded=1`, so it fires this once, the night it is downloaded, and costs nothing afterwards. The limit is the [store calibration](../reports/2026-11-22-edge-band-calibration.md)'s, which found no GSV band under 0.0745 and no cap on a GSV stitch, and whose rule D1 could not confirm 0.05; the detail names the first pano. It is not a frame disagreement and is not in that count. Judge it against `scan_black_bands.py`'s ledger | [ops: Edge black bands](ops.md#edge-black-bands) |
| `served-larger-kept` | **Only while `gsv.KEEP_SERVED_LARGER_ORIGINALS` is on; it ships off** ([#185](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/185) Part 2). One or more GSV panos Google serves larger than the app's frame were kept at Google's frame as `<pano_id>.native` beside an app-frame `<pano_id>.jpg`, or had that copy rebuilt from an original on disk. The pano is ledgered, so it fires once per pano; the app's record is wrong. The detail names the first pano, and the run summary carries the count as `served_larger_kept`. Not in the `frame-disagreement` count. It also fires, **every run**, for a pano Google no longer serves at all while a `<pano_id>.native` that no copy can be made from sits beside it (`gsv.KeptOriginalRetiredError`, never ledgered): its own end-of-phase line and its own half of the detail (`N retired pano(s) beside a kept original ...; first: <pano_id>.native`), not in `served_larger_kept`, and counted as an answer (Google answered), so neither field 20 nor `images-no-success` counts it | [ops: a pano kept at a larger frame](ops.md#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records) |
| `image-ledger-unusable` | `pano_id_log.csv` could not be read or parsed (a field over `csv.field_size_limit()`, [#203](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/203)); the image phase, or the store pull, sat the run out without attempting a pano, and fields 7–11 of the `log.csv` row are blank. The depth phase is unaffected. A bad byte, a NUL or a stray quote costs one row and is not this | [ops: repairing the image ledger](ops.md#repairing-an-image-ledger-the-phase-cannot-read) |
| `incomplete-on-disk` | A `.jpg` the image phase or the store pull found on disk with no ledger row is not a whole JPEG (it failed the end-of-image check and a full decode, [#239](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/239)). It was not ledgered and was left in place, and it is counted in field 9; the detail is the count and the first path. It recurs every run until someone acts | [ops: a stored file that is not a whole JPEG](ops.md#a-stored-file-that-is-not-a-whole-jpeg) |
| `pano-id-unsafe` | Ids in the pano list that are not a provider id (`downloaders.common.PANO_ID_SHAPE`: letters, digits, `_`, `-`, then optional `.` padding) were dropped before any fetch or ledger write: the id becomes a path on the store, and the app stores whatever a browser sent. No floor, since production held none on 2026-11-23. Recurs nightly until the `pano_data` row is deleted (a probe) or the shape is widened (a new id form) | `scrape.log`'s `dropped` line |
| `pano-list-empty` | The pano list was empty as served (a list the source filter emptied is that filter's condition instead) for a store whose ledgers show it has scraped before | the server's `/adminapi/panos` |
| `no-run-summary` | *(the queue's own)* An `ok` run left no readable run summary, so its conditions are unknown — a check that did not run has not passed. Also what an operator's own `--run-summary-file` after `--` produces, so do not pass one through the queue | [Extra passes](#extra-passes) |
| `conditions-unreadable` | *(the queue's own)* The summary's `conditions` was present but not a list of objects with a non-blank string `code`. (An unknown code is kept, with its whitespace collapsed to single spaces, so a newer runner can still fail the night on one line.) | — |
| `pano-schema-drift` | 90% or more of the pano list's records lack `pano_id` or `source` — a renamed field. **Neither phase runs and nothing is ledgered.** Missing `width`/`height` are reported on both channels but are not this condition since [#184](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/184): a GSV pano without them takes its frame from photometa | [API fields](api-fields.md#adminapipanos--the-downloaders-pano-list) |

### Extra passes

Pass 1 gives every city its guaranteed slot, `--city-max-runtime`, in the night's rotated order: that is the
head-of-line guarantee, and it is unchanged. Then, **while a full slot of the window remains, the cities whose
previous run stopped on its budget are run again**, each with the larger of a slot and an equal share of what
is left, recomputed as each one starts; passes repeat until a slot no longer fits or nobody hit their budget.

Why ([#43](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/43),
[report](../reports/2026-09-09-depth-backfill-first-nights.md)): three nights into the depth backfill the queue
was using 477 of its 690 minutes. Thirteen small cities were already complete and exited in seconds, giving
nothing back, while every city with a backlog was capped at 12 minutes whether it had 400 panos left or
270,000 — so the five largest cities were 240–463 nights out while a third of every night went unused, and the
share grew every night a small city finished. Spending the window on whoever still has work is what "size the
window to the night, not the work" was always supposed to mean.

Three rules that are load-bearing:

* **Who has work is read from what the runner reported, not from how long the queue watched it.** The queue
  passes each city a `--run-summary-file`; `DownloadRunner` writes what stopped each phase, and a phase that
  stopped on `max-runtime` — either phase — is one that would have kept going. (The same file carries the
  run's [conditions](#a-city-can-finish-ok-and-still-fail-the-night), which decide the exit code, not who is
  re-run.) Only an `ok` run qualifies: a
  crash says nothing about work left and re-running it is a crash loop; a timed-out city was killed past its
  budget and would be killed again. Nothing crosses nights and nothing reads the store.

  Timing the subprocess instead is wrong in **both** directions, because the queue measures from spawn to
  exit while the runner's budget clock starts only after its pano-list fetch. A *complete* city whose
  `/adminapi/panos` prologue outlasts its 12-minute slot exits having downloaded nothing and still measures
  over budget — so it was re-run in every pass of every night, forever. And with the production
  `--min-depth-runtime 6`, a city whose image phase stopped on its reserved 6-minute share while depth then
  exhausted its own list exits at minute ~6.4 of 12 — so the city that most needed the leftover window was
  the one denied it.

  The other stop reasons are reasons **not** to re-run, and each has to arrive as itself rather than
  collapsed into "stopped early": `blocked` (from either phase — the image phase reports it when Google's
  push-back stopped GSV, [#162](ops.md#when-google-pushes-back-on-the-image-phase)) means the host is standing down for six hours and a re-run would
  spend the slot rediscovering that, `consecutive-failures` is a tripped breaker that would trip again (or,
  marked `ended_on_budget`, a network streak that ran out the budget, which a re-run would walk back into), and
  `max-requests` is a per-process cap the operator asked for, which re-running would silently multiply. If no
  summary arrives at all the queue falls back to the old elapsed-time rule, which is at least a *necessary*
  condition. That case is narrower than it sounds: a `DownloadRunner` from before the flag existed does not
  quietly write nothing, it refuses the unrecognised argument and exits 2, so a queue newer than its runner
  books every city `FAILED (exit 2)` and re-runs none of them; and a runner killed mid-run exits nonzero,
  which is never re-run either. What actually reaches the fallback is an `ok` run whose summary could not be
  written (the runner warns on stdout) or one where an operator's own `--run-summary-file` after `--` won.
* **The share is never below a slot, and the depth reservation moves with it.** 213 minutes over 39 working
  cities is 5.5 each, below the production line's `--min-depth-runtime`, which would zero every image phase
  and mail a warning per city; and a fraction of a minute can kill a city inside its pano-list fetch. So
  `--city-max-runtime` is both the pass-1 guarantee and the floor under every later share, and extra passes
  need both it and `--max-runtime`.

  Symmetrically at the top end: `--min-depth-runtime` is a *share* of `--max-runtime`, so the queue scales it
  by the same factor it enlarges the budget by. Passing it through unchanged would hand a 120-minute endgame
  slot 114 minutes of image phase and leave depth the same 6 it had in pass 1 — the opposite of what these
  passes exist for. It is only ever scaled up, never down: pass 1's last city can be clamped *below* the slot
  by what is left of the window, and enlarging the reservation towards a smaller budget is how you get a run
  that downloads no images at all.
* **A later pass never reports a city as "not reached".** That alarm belongs to pass 1: a fleet whose
  guaranteed slots do not fit its window is not completing. Running out of window in pass 3 is the design
  working. A crash in a later pass still fails the night, because a crash is a crash.

What it looks like: the queue log gets `pass 2 starting: 17 cities still had work, 213.0 min of window
left`, and the summary a line per pass — `pass 2: 17 cities re-run in 204.0 min - chicago-il 12.0, …`. The
"N/M cities ok" figure counts pass 1 only, one per city.

**A city re-run in a night writes one `log.csv` row per run**, which the [analyzer](log-analyzer.md) does
not yet expect: its "Multiple runs logged on the same calendar day" rule fires at INFO for every re-run
city, and its 30-*row* recent window covers about ten days once a city writes three rows a night. Both are
addressed in #124; until that lands, read those INFO lines as the extra passes working rather than as
something wrong.

**One queue at a time.** The queue takes an advisory lock (default: the system temp directory, *not* the store
— the store is a network mount whose lock semantics are not guaranteed, and the overlap being prevented is
between runs on this host). The OS releases it when the holding process dies, so a killed run does not wedge
the fleet the way a leftover lock file would. Nothing in this repo had a lock before: with 53 unsynchronised
slots, a slow run and the next slot could put two processes on one city's `pano_id_log.csv`, `log.csv` and
`scrape.log`.

The queue writes its own rotating `scrape_queue.log` at the **store root**, beside the per-city directories.
It answers "what ran last night, in what order, and how long did each city take" — which no per-city log can,
because none of them can see the ring.

### One city, by hand

The queue is a driver, not a replacement for the runner. A single city is still just:

```cron
0 1 * * *  /srv/sidewalk-panorama-tools/.venv/bin/python \
             /srv/sidewalk-panorama-tools/DownloadRunner.py \
             sidewalk-columbus.cs.washington.edu /mnt/panostore/columbus-oh \
             --max-runtime 360 --min-depth-runtime 60
```

* **Give it the venv interpreter by absolute path.** Cron's `PATH` is minimal, and `source activate` buys
  nothing a direct path doesn't.
* **The exit code is the run's own**, so the queue — and the night's message — can read it. `SIGTERM` becomes exit
  143 *after* the `finally` that writes the `log.csv` row, so stopping a run still leaves evidence. A tripped
  image breaker — #113's, or GSV's push-back breaker — is exit 1.
* **Nothing is written relative to the CWD.** `scrape.log` and `log.csv` both land in `<storage-dir>`.
* **Sizing:** `--max-runtime` is the slot, `--min-depth-runtime 60` reserves the tail for depth. Overlapping
  city runs share Google's patience — see the per-process caveat in
  [Depth maps](depth.md#being-a-good-citizen-of-googles-servers).

### If the pano store is on another host

Mount it once on the scraper box and point `<storage-dir>` at the mount — the runner has no opinion about
what kind of filesystem it writes to. An `/etc/fstab` sshfs entry, a systemd `.mount` unit, or NFS all work;
what matters is that the mount is up before the cron slot and reconnects on its own. For sshfs, roughly:

```
user@store.example.edu:/panos  /mnt/panostore  fuse.sshfs
    _netdev,IdentityFile=/root/.ssh/id_rsa,reconnect,ServerAliveInterval=15,allow_other  0 0
```

A systemd `.mount` unit is the version running in production since 2026-09-01. Three things about it are not
obvious. The unit's **filename must match the mount point** — `/mnt/panostore` becomes `mnt-panostore.mount` —
or systemd refuses to load it. systemd mounts as **root**, so the identity file and the host key must be where
*root's* ssh looks, under `/root/.ssh/`: an entry in the cron user's `known_hosts` is never consulted, which is
a location problem rather than a permission one (root can read the file either way), and ssh rejects a private
key whose mode is more permissive than `0600`. And **`uid=`/`gid=` hand the mounted files to whoever cron runs
as** — substitute that account's real ids rather than assuming 1000, because with `default_permissions` a wrong
id gives a mount that looks healthy while every write returns `EACCES`.

```ini
[Unit]
Description=Pano store (sshfs)
After=network-online.target
Wants=network-online.target

[Mount]
What=user@store.example.edu:/panos
Where=/mnt/panostore
Type=fuse.sshfs
Options=IdentityFile=/root/.ssh/id_rsa,port=2222,reconnect,ServerAliveInterval=15,ServerAliveCountMax=3,allow_other,default_permissions,uid=1000,gid=1000
TimeoutSec=90

[Install]
WantedBy=remote-fs.target
```

Two things deliberately absent. `allow_other` needs `user_allow_other` in `/etc/fuse.conf` only when a
**non-root** user mounts; `fusermount` skips that check for root, so a systemd unit does not need it. And
`_netdev` is an fstab-generator directive — a native unit derives no ordering from `Options=`, so the explicit
`After=`/`Wants=` is what actually does the work.

**The queue's guard is the store marker.** `scrape_queue.py` refuses a `--store-root` without a
`.pano-store` file in it — exit 5 at startup, `store_missing` for each city due after a mid-night drop — and the
file lives on the remote store, so an unmounted mount point never has it
([ops: the store marker](ops.md#the-store-marker), #161). The hardening below stays as defence in depth, and
still matters for a hand run of `DownloadRunner.py`, which does not check the marker.

**Harden the mount point itself.** This is the one failure the unit makes *more* likely rather than less:

```bash
chown root:root /mnt/panostore && chmod 555 /mnt/panostore
```

`reconnect` only covers the ssh session dropping *within* sshfs's lifetime. If sshfs exits, the unit goes
inactive and the mount point reverts to an ordinary local directory — and if that directory is writable, the
next cron run downloads into the root filesystem instead, reports success, and fills the disk. An unwritable
mount point turns that silent corruption into the ordinary per-pano write failures described next. (An
`.automount` unit is the other answer; it remounts on access rather than failing.)

A store that is full — or unmounted, *provided the mount point is unwritable as above* — shows up as counted,
retried per-pano failures, never as a crash and never as a ledgered permanent verdict, so the next run picks the
work back up once the mount is fixed. The depth
phase's circuit breaker prints the failure breakdown by cause, which is how you tell a full disk from Google
pushing back ([Depth maps](depth.md#being-a-good-citizen-of-googles-servers)).

### Migrating off the old Docker image

Until August 2026 the supported path was a `projectsidewalk/scraper` image whose entrypoint sshfs-mounted the
store *inside the container*, which is why the documented `docker run` needed `--cap-add SYS_ADMIN
--device=/dev/fuse --security-opt apparmor:unconfined`. Most of that machinery existed to undo problems Docker
itself introduced: forwarding `SIGTERM` past PID 1, keeping the runner's exit status from being clobbered by
the unmount, and stopping `/app` — a CWD that died with the container — from swallowing the logs. Running the
venv from cron needs none of it.

To migrate: create the venv as above, mount the store on the host, replace each `docker run` crontab line with
the form above, and drop the `id_rsa` that used to be baked into the image. Flags and semantics are unchanged.
Nothing about the store's on-disk layout changes, so a store the image has been writing to since 2022 is
picked up as-is.

**Done on the production box 2026-09-01**, and two things about it are worth passing on.

The per-flag promise above held, but **the sizing did not transfer** — and the retired crontab was not what this
page recommends. Every city carried `--max-runtime 1320` and no `--min-depth-runtime` at all, against the
`360 / 60` above. That is harmless only while runs finish in seconds because they have nothing to download.

Sizing is also not a per-city question. With ~50 cities on a 15-minute stagger the schedule spans half a day, so
no `--max-runtime` large enough to do real work avoids overlap and shrinking the flag alone cannot fix it: the
levers are the stagger and how many runs may overlap. That matters most for depth, whose throttle is
per-process — see [Depth maps](depth.md#being-a-good-citizen-of-googles-servers).

## Imagery sources

Each pano is dispatched to a source-specific module by the `source` field from `/adminapi/panos`; the modules
live in [`downloaders/`](../downloaders). Three sources are supported: `gsv` and `panoramax` always, and
`mapillary` when `MAPILLARY_ACCESS_TOKEN` is set. Panos with any other `source` are skipped with a warning,
and are deliberately **not** written to `pano_id_log.csv`, so a later run (or a later release) can still
pick them up. In [store mode](#pulling-from-the-project-sidewalk-pano-store) none of this section runs; the
bytes come from the Project Sidewalk store.

All three sources also carry the **width tripwire**: a panorama wider than 16384 px — the widest an
8192-class GPU can render — gets an `over the viewer ceiling` warning in `scrape.log` and on stdout, and is
downloaded exactly as it would have been otherwise. The **first** run on a host to see one also exits 1, so
the failure-only alarm delivers it once; a latch file then keeps later runs to a warning (see
`--width-alarm-latch`). What it means, the latch, and what to do are in
[Operations](ops.md#the-width-tripwire).

**Google Street View (`gsv`)** — no configuration needed. Stitches 512×512 tiles from Google's undocumented
`cbk?output=tile` endpoint into one equirectangular JPEG (if cbk stops answering, [Operations](ops.md#if-the-cbk-tile-endpoint-dies-moving-to-streetviewpixels-pa)
has what that looks like and the checklist for moving to `streetviewpixels-pa`). To choose the zoom it asks Google's photometa
endpoint — the one the depth phase already uses, without the depth payload, a 16 KB answer — which zoom
levels this pano is served at, and picks the highest level that is exactly the tile grid the app's
`width`/`height` implies ([#74](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/74)).
If no level is (or its tiles are not 512 px), the pano is **refused** rather than stitched: fetching anyway
would save the top-left corner of a larger pano at the app's exact dimensions, with nothing in the file to
show it.

The tile mechanics - the fan-out, the two-tile probe, the frame check, the stitch and the classification
of Google's refusals - are the installable module `sidewalk_panorama_tools.gsv_tiles`
([#222](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/222) step 2), which a project
outside this repo can pin and compose itself
([Fetching a GSV panorama](geometry.md#fetching-a-gsv-panorama--sidewalk_panorama_toolsgsv_tiles)); since 1.3.0
a consumer has the one call `fetch_equirect` there, while this scraper keeps composing the pieces with its
ledgers. What follows about verdicts, refusals and the latch is this scraper's policy around it.

If photometa is unavailable, or says the pano is gone, the older two-tile probe picks the zoom instead (a
fully black tile at both zoom 5 and zoom 3, **on a 200**, means there is no imagery — still the only evidence
a permanent "no imagery" verdict rests on; see below). The probe cannot tell a frame from a crop, so on that path three more tiles
are checked before the fan-out, and either mismatch is the same refusal. Imagery in a tile just past the
frame's grid (one column right, one row down) means Google serves the pano **larger** than the app's frame.
A black tile in the grid's own last column, on its middle row, means Google serves it **smaller**: an app
frame of 16384×8192 on a pano served at 13312×6656 has nothing past its grid, and before
[#181](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/181) it passed, stitched about a third black (under the stitcher's 50% limit) and was
ledgered as a success. "Black" is exact zero luma, the same rule the probe uses. The check runs only after
the probe found imagery, which matters: Google answers a retired pano with black tiles everywhere, so that
pano gets the probe's permanent verdict and never reaches the in-grid tile. The first photometa failure, refusal or fresh latch in a
run is announced once on stdout and in `scrape.log` (photometa saying a pano is gone is not: a retired pano
is ordinary, and photometa did answer); after three photometa failures in a row that run stops asking
photometa at all, and after one refusal it stops at once. A refusal *from Google* on that photometa
request writes the same block latch the depth phase uses (see
[Depth → Being a good citizen](depth.md#being-a-good-citizen-of-googles-servers)): for the next 6 hours
every city on this host takes its zooms from the probe, the depth phase stands down, and the depth pacer's
earned standing is forfeited, exactly as a depth-phase refusal forfeits it.

**A refused pano** is a `WARNING` on stdout and one `ERROR` in `scrape.log`, both containing
`frame disagreement`; it is counted among the night's image failures (`log.csv` field 9, which also carries
older failures, so the count is not readable from there), is not written to `pano_id_log.csv`, and is
retried every run. Since [#185](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/185) the
image phase also counts them: a nonzero count prints one end-of-phase `WARNING` on both channels, is written
to the run summary as `frame_refusals`, and is the `frame-disagreement`
[condition](#a-city-can-finish-ok-and-still-fail-the-night), so the night exits nonzero and its message
carries it. The count is deliberately not a `log.csv` column. The remedy is on
the app side: a SidewalkWebpage `gsv_data` refresh that brings the pano's stored `width`/`height` up to what
Google serves now. Expected volume is near zero: all 651 live panos sampled by the
[2026-08-09 photometa census](../reports/2026-08-09-photometa-census.md) served exactly the dimensions the
app stores. Keeping a pano Google serves strictly larger, at the same aspect, instead of refusing it is built
behind `gsv.KEEP_SERVED_LARGER_ORIGINALS`, which ships **off**
([ops: a pano kept at a larger frame](ops.md#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records)).

**A stitch with a deep black band at its edge is saved and flagged, never refused**
([#179](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/179)). After the atomic save,
`gsv.download_single_pano` measures the band of exact black along the bottom and right edges; one deeper than
`common.EDGE_BAND_MAX_FRACTION` (5% of the frame) is one `WARNING` per pano on both channels (the lines
contain `edge band` and `black`, never `frame disagreement`), one end-of-phase line, and the `edge-band`
[condition](#a-city-can-finish-ok-and-still-fail-the-night), which fails the night. It is **not** a frame
disagreement and does not touch that count. The pano is ledgered `downloaded=1` like any other success, so
it is said once, ever. Why saved: the store is an archive, a refused pano that Google later retires is lost
for good, the store calibration found no cap on a GSV stitch and could not confirm the limit, and since the frame checks above both arms refuse a frame larger than
served before the fan-out, so what reaches this check is the class nobody has measured (a real black nadir
cap deeper than 9°, or black tiles inside the pano), which a refusal could not clear. The threshold, its
calibration, the morning's checklist and the sweep for panos already on the store are in
[Ops → Edge black bands](ops.md#edge-black-bands).

A new pano costs one photometa request where the probe cost two; a pano the probe has to answer costs the
two probe tiles plus the two frame-check tiles (plus the photometa request that failed, if one was sent); a
retired one costs one photometa request plus the two probe
tiles, once. The tiles are then fanned out concurrently with `aiohttp` and `backoff` retries, pasted into a
canvas sized from the app's width/height, and upscaled with LANCZOS when only a lower level exists. One
visible consequence: historic **five-level** panos (5376×2688) now download at their native zoom 4 and count
as plain successes. The probe could only answer zoom 5 or 3, so where it answered 3 they were upscaled and
counted as fallback successes; a city's `log.csv` field 8 can therefore drop while field 7 rises by the same
amount. The tile-resolution history is written up in
[reports/2026-08-07-cbk-tile-resolution.md](../reports/2026-08-07-cbk-tile-resolution.md).

The tile retry policy distinguishes Google refusing us from the network misbehaving (#162). Until then every
tile error — a 429 and a 403 included — was retried 10 times with uncapped exponential backoff: 5,120
requests per refused 16384-wide pano, which is a soft refusal being escalated by the client. Now:

| Tile answer | Retried? | Push-back? |
|---|---|---|
| HTTP 429 or 403, or a landing URL (or redirect hop) on Google's `/sorry/` or `consent.google.com` interstitial, whatever status the interstitial answers with | never | yes |
| any other 4xx except 408 (404 included) | no | no — an ordinary failure, retried next run |
| 5xx, 408, a timeout, a connection error, a non-JPEG body | yes: up to 10 tries, each wait capped at 32 s, and no retry once the tile has spent 120 s of its own time: time waiting for a download slot does not count, whether before its first request or before a retry, while the requests themselves and the waits between retries do | no |

The interstitial check is the depth phase's rule carried over by analogy; no CBK interstitial has been
observed. Nothing that used to succeed on a retry is lost by not retrying a 4xx: every retired pano measured
answers 200 with an all-black body, not an error status. The 120 s is checked after each failed try, so the
last wait can run past it by up to one 32 s wait, and a single try is bounded separately, by aiohttp's default
300 s per-request timeout.

A refusal also **abandons the rest of that pano's fan-out**: the tiles already in flight (at most
`thread_count`, 8 by default) finish, and no further tile is requested. An ordinary failure does not abandon
anything — the other tiles still complete, as they always have. Each pano leaves at most one line in
`scrape.log` about its tiles:

| Pano | `scrape.log` |
|---|---|
| refused | one ERROR from the image loop: `Failed to download pano <id> (HTTP 429): refused by Google: tile (x, y) answered HTTP 429; 8 of 512 tile requests made, the rest abandoned` |
| failed after retries | one ERROR, `N/M tiles failed after K tile retries; first failure: ...`, plus the loop's usual line |
| succeeded after retries | one INFO, `stitched after K tile retries` |

`backoff` itself logs nothing any more. Capping its logger at WARNING would not have been enough: its
per-retry lines are INFO but its per-tile give-up line is ERROR, 512 of them for a pano whose every tile failed.
#### A GSV pano with no width/height

`/adminapi/panos` does not always carry a pano's dimensions. It omits the keys for a null, and some cities
hold none: washington-dc served 78,300 of its 78,301 records without them on 2026-10-06
([SidewalkWebpage#5667](https://github.com/ProjectSidewalk/SidewalkWebpage/issues/5667)). Until
[#184](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/184) such a pano was ledgered
`downloaded=0` before any request, which wrote off 1,349 DC panos on 2026-09-24/25. Now the frame comes from
photometa:

| Photometa says | What happens | Requests | Ledger |
|---|---|---|---|
| the served levels, 512 px tiles | the top level **is** the frame, saved at Google's served size. The [#121](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/121) width tripwire runs on that width | 1 photometa + the tiles | `1` |
| the served levels, but the top level's own tile grid is not one of them (a pyramid cut short at the bottom: the stitcher derives its zoom from the width, so it would fetch the top-left quarter and upscale it) | refused as a `frame disagreement`, the same `choose_zoom` check the dimensioned arm runs | 1 | none, retried |
| the served levels, other tiles | refused as a `frame disagreement`, as for any pano | 1 | none, retried |
| not found | the zoom probe runs, as for any pano. Two black 200 tiles are the permanent verdict. Imagery without a frame is `FrameUnknownError`, a transient - **not** a `frame disagreement`: "not found" says nothing about the frame, there is no app frame to disagree with, and nothing on the app side could fix it | 1 + 2 | `0`, or none, retried |
| nothing: a fresh block latch, given up for the run, failed or refused | `FrameUnknownError`, a transient. The probe is not sent, since it cannot supply a frame | 0, or the 1 that failed | none, retried |

Each such pano leaves one INFO line in `scrape.log` (`frame from photometa: WxH at zoom Z`), and the image
phase ends with a count on both channels: `N GSV pano(s) took their frame from photometa ...; M GSV pano(s)
had no frame tonight (photometa unanswered, or not found while the tile probe saw imagery) and retry next
run`. A frameless pano raises, so it counts toward
`images-no-success`; a `frame disagreement` is Google answering and does not. `refetch_panos.py` is unchanged:
it works from stored files, which always have dimensions, and `resolve_zoom_and_dims` still returns `None` for
a record without them, at zero requests.

**The saved frame is Google's, not the app's.** The cropper reads labels against the stored JPEG when the
label row has no `pano_width`/`pano_height`, and for these panos it has none. washington-dc's 248,943
cvMetadata labels all carry null dims, and 248,486 a negative `pano_y`, so the `out_of_frame` preflight
refuses nearly all of them: the coordinates are in no frame anyone can name, which is an upstream question
(SidewalkWebpage#5667), not one the downloader can settle.

#### A GSV user photosphere (`CAoS…` id)

A GSV pano id that begins `CAoS` is a user-contributed photosphere, not a Street View capture, and the cbk
tile endpoint has nothing for it: the zoom probe answered **400** for every one of 27 such ids (2026-10-21).
Since [#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166) a non-200 probe is a
transient raise, so before [#223](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/223)
they were retried every night and never reached the store, though labels sit on them: 27 of the 102 labelled
panos missing from the store when panos were staged for the validator retrain (2026-10-20).

The id is base64url (with `.` standing for `=` padding) of a small protobuf, `08 0a 12 <len>` followed by
`<len>` bytes of the photo host's own photo id, and `https://lh3.ggpht.com/p/<photo id>=s0` serves the
full-size equirectangular original. So `gsv.download_single_pano` takes a photosphere down its own branch,
after the on-disk check and before photometa: **one request** to the photo host (the probe's retry policy and
30 s timeout), and never photometa, the probe, a tile, the block latch or the pace file. An id that does not
decode to exactly that protobuf takes the cbk path as before, with one INFO line.

| The photo host answers | What happens | Ledger |
|---|---|---|
| 200, `image/jpeg`, a complete JPEG (SOI first, an EOI that closes the main image - last, or followed by at most a 64 KB trailer, the [store-mode rule](#pulling-from-the-project-sidewalk-pano-store) - and a decodable frame) at the app's width/height | the response bytes are saved **verbatim**, trailer included (the host's own encode, no re-encode); the width tripwire, the edge-band flag and the display-copy switch run as for a stitch | `1` |
| the same, at a frame the app disagrees with | refused as a `frame disagreement`, the same `WARNING`/`ERROR` and the same `frame-disagreement` condition as a stitch's refusal; nothing written | none, retried |
| the same, and the app has no width/height | the served size **is** the frame, as photometa's top level is for a stitch; one INFO line, `frame from the photo host: WxH`. Not counted in the image phase's "took their frame from photometa" line, since photometa was not asked | `1` |
| a landing on Google's interstitial, at any status; or a 429, which the session's retry policy retries and gives up on | raises as push-back to the [image-phase breaker](ops.md#when-google-pushes-back-on-the-image-phase), as a probe's would | none, retried |
| **400 with a `text/html` body, for a photo id of the `CIHM…` or `CIAB…` form** | the host refuses the *form*, not the pano: the one permanent verdict that rests on the photo host (below). One INFO line, `refuses the CIHM form of photo id`; nothing written | **`0`** |
| any other status (a 400 for the `AF1Qip…` form or with another content type, a 403, a 404, a 5xx) | raises `PhotosphereHostError`: transient, and deliberately **not** push-back. A 403 here is one photo's answer (private, removed), not the host's, and three in a row would otherwise trip the breaker and stand every city's depth phase down for six hours. A 404 is not a verdict either: the host 404s photos it serves on other requests, and its 404 body is one of two pages ([the 2026-11-09 study](../reports/2026-11-09-photosphere-404s-and-trailers.md)). A 4xx is set aside by `images-no-success` (below) | none, retried |
| 200 with a body that is not a complete JPEG (HTML, another Content-Type, cut short, a trailer past 64 KB) | raises `PhotosphereBodyError`; nothing written; set aside by `images-no-success`. A camera trailer is not this: 7 photospheres raised it every night until 2026-11-09 under an EOI-last check, and all 7 were complete images with a 111-byte Samsung `Image_UTC_Data` trailer or zero padding | none, retried |

**One permanent verdict rests on the photo host, and it is keyed on the status, the form and the host's own error page together** (the body signature, as the Panoramax verdict asks for the catalog's). Photo
ids come in three forms, read off their leading letters (`gsv.photosphere_form`). The `AF1Qip…` form is served:
200 with dimensions equal to `/adminapi/panos`'s in 24 of 24 measured (21 on 2026-10-21, 3 on 2026-11-04), and
every one of chicago-il's 285 answered 200 in the 2026-11-05 sweep. The older `CIHM…` form and the `CIAB…`
form are refused **as forms**: all 598 CIHM and 30 CIAB ids in chicago-il's list answered 400 with the same
1,555-byte error page, and one id of each form answered 400 at `lh3.googleusercontent.com/p/` and
`lh5.googleusercontent.com/p/` too, where the AF1Qip control is served
([the study](../reports/2026-11-05-photosphere-forms.md)). So a 400 for one of those forms is ledgered
`downloaded=0`, like a pano cbk answers black tiles for, and asked once rather than every night: it is an
exception to [#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166)'s "a non-200 is
never a verdict", carved out on that measurement and no wider. A 400 for the `AF1Qip` form has never been seen,
so it is unmeasured and stays a raise. A new CIHM or CIAB id is still asked once, so if the host ever serves the
form the new ids simply download, with no signal of their own; the ones already ledgered stay written off until
someone notices and re-admits them. The verdict does not count toward the
[consecutive-permanent-failure breaker](ops.md#when-the-image-phase-stops-trusting-a-source) either, nor reset
it: that breaker guards against cbk answering black tiles across the board, and a photosphere's answer comes
from the photo host, so a quiet night's 276 of them in a row (chicago-il) is normal, not a trip. What the verdict does *not* say is that the picture is gone: three Google hosts refuse the
form, and whether a fourth serves it is an open question in the study. The same study found every `CAoS` row
the fleet had ever ledgered to be a `0` from before 2026-09-17, 901 of them `AF1Qip`, which is what
[`readmit_photosphere_writeoffs.py`](ops.md#re-admitting-the-photosphere-write-offs) is for.
`refetch_panos.py` keeps its probe-only path, so a `CAoS` id there is still a transient 400.

**Depth:** photometa answers "not found" (code 2) for a photosphere, 2 of 2 measured on 2026-11-04 (one of each
form), so photospheres carry no GSV depth payload as far as photometa is concerned. The depth phase ledgers
them `unavailable` at one request, once, with no code of its own for them.

**What the ledger learns from GSV.** One answer is permanent and writes a `downloaded=0` row: no imagery at
either zoom, which means **both** zoom probes came back **200** with a fully black tile (Google's answer for a
pano id it has retired). Until [#184](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/184)
a pano with no reported width/height was a second one, decided before any request; it now asks photometa
([below](#a-gsv-pano-with-no-widthheight)). Photometa
never writes that row on its own: when it says a pano is gone, the probe is asked anyway, and only its two
200s make the verdict. A photometa refusal of the frame (`frame disagreement`, above) is not a verdict either. Any other
status on a probe — 403, 404, 410, a 206, a final 3xx — raises, even when its body is a black JPEG: the pano
counts as tonight's failure, gets no ledger row, and is asked again next run. 429 and 5xx should normally not
get that far, since the retry policy owns them and an exhausted retry raises; one that did would raise here
like any other non-200. A probe that raises with 403 or 429, or that landed on Google's interstitial (a 200
captcha page included), is also **push-back** and counts towards [the push-back
breaker](ops.md#when-google-pushes-back-on-the-image-phase); every other status is an ordinary failure. The same rule covers the frame check's three tiles
(`frame_covers_pano`) — run nightly on the probe path, and by `refetch_panos.py` for every pano — where a non-200
black edge tile used to read as "the frame covers the pano" ([#166]).

**Mapillary (`mapillary`)** — resolves `thumb_original_url` through the
[Graph API v4](https://www.mapillary.com/developer/api-documentation) and downloads the original-resolution
equirectangular image. Requires a token:

1. Create one at <https://www.mapillary.com/dashboard/developers> (default read scopes are enough).
2. Export it as `MAPILLARY_ACCESS_TOKEN` before running — read it rather than typing it on the command line,
   so it never lands in `~/.bash_history`:

```bash
read -rs MAPILLARY_ACCESS_TOKEN && export MAPILLARY_ACCESS_TOKEN
python3 DownloadRunner.py <sidewalk-fqdn> <storage-dir>
```

The downloader sends it as an `Authorization: OAuth` header, never as an `access_token` query parameter, so
it cannot reach a URL — which matters because `requests` puts the full URL into an `HTTPError`'s message,
and `DownloadRunner` logs that verbatim for a failed pano. That is not a hypothetical: production's
`scrape.log` held a live token in cleartext, on the shared store, after a night of Mapillary 400s.

**What the ledger learns from Mapillary.** Two answers are permanent and write a `downloaded=0` row: a 404,
and a 200 whose body names the image and carries no `thumb_original_url`. Everything else raises and leaves
no row, so the pano is retried next run: any other status, a body that is not JSON, a JSON body that is not
the record asked for, a 200 carrying Meta's `{"error": {...}}` envelope, a 404 whose envelope carries the
auth signature (code 190, or type `OAuthException`), and an image body that is not a JPEG. The envelope
checks are the defensive ones. Every auth failure measured on 2026-09-05 was a non-200 wearing that
envelope, and a real expiry answered 400, so no observed condition reaches them; they cover the one
condition nobody can measure without a live token, a token lacking the needed scope. The 404 check is keyed
on the auth signature rather than on any envelope because a Meta-style 404 for a retired image carries an
envelope too, and refusing those would re-request every retired image nightly forever. The stakes are the
same either way: one night of bad auth read as a verdict on the panos wrote 161 false rows into a city's
ledger on 2026-09-01, and replacing the token recovered none of them until the file was hand-edited on the
store.

Measured 2026-09-06 with the production token: Mapillary answers an id it does not have with a **400**, not
a 404, carrying `code` 100 / `error_subcode` 33 and a message that itself conflates "does not exist" with
"cannot be loaded due to missing permissions". That answer raises like every other 400 and is not ledgered:
a token lacking the needed scope would produce the same body for every pano in the city, which is the
2026-09-01 incident by another route. The cost is one metadata request per retired image per night. A 404
has never been observed, so the 404 branch is the documented shape rather than the measured one.

That leaves **one permanent-verdict path reachable in production**: a 200 that names the image and carries no
`thumb_original_url`. The scope-less token — the one auth condition nobody can measure without a live token —
need not arrive as an envelope at all: Meta's Graph family commonly answers a permission-denied field by
*omitting* it from an otherwise healthy 200 record, which is exactly that shape, and it would ledger every
pano in the city.

**So that path has a run-level breaker** ([#113]). Three consecutive permanent verdicts from one source stop
this run ledgering that source: its remaining panos are left unattempted, the run says so on stdout and in
`scrape.log`, and it exits nonzero — which `scrape_queue.py` books as a failed city, so the night's message
carries it. The
verdict that trips the breaker is itself withheld, so a trip costs two false rows rather than three.

It is keyed on the **source**, not on the no-rendition verdict specifically. That is broader than the shape
above by design: it also covers a mass 404, which carries identical risk and has simply never been observed.
And it costs nothing in headroom, because the base rates differ by over two orders of magnitude — measured over
the production ledgers on 2026-09-06, richmond-va (the only Mapillary city, whole corpus after the 2026-09-05
catch-up) has **0 permanent verdicts in 9,229 rows**, while the large GSV cities run **7.9–8.4%** because
retired imagery is permanent and ordinary. A source-blind breaker would stop a healthy GSV city about every
1,700 panos, which is why `MAX_CONSECUTIVE_PERMANENT_FAILURES` is a per-source table.
A new imagery source declares its own threshold there rather than growing a second breaker — and a source
with no entry has **no breaker at all**, so adding one is part of adding a source.

**GSV has an entry too, at 50**
([#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166)). A permanent GSV verdict rests
on two black probe tiles that both came back 200, which is how a retired pano is answered — so if the cbk
endpoint ever answered black 200s everywhere, the city's whole unattempted GSV backlog would be ledgered
`downloaded=0` in one night, with exit 0. The push-back breaker below cannot see that, because a black 200 is
not a refusal. The threshold is 50 rather than 3 because retirement is common: ~52% of labelled panos
fleet-wide, and a first-night backfill's share is its own and unmeasured (assume it could be 80–90%). The
image loop shuffles its candidates (`random.shuffle` over the whole list, every source mixed), so a natural
streak is a run of independent draws: at 80% retired a run of 50 comes about every 350,000 panos and at 90%
about every 1,900, where a run of 3 comes every few panos. A real outage still trips within 50 panos on its
first night, at a cost of 49 false rows per city per night instead of Mapillary's two. **The 50 is
provisional**: it is to be re-set from a fleet measurement of the longest natural run of GSV `downloaded=0`
verdicts per city per night, and it is one line, `GSV_MAX_CONSECUTIVE_PERMANENT`.

**Panoramax took its entry with its first city** ([#110](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/110)),
also at 3, and needs it more than Mapillary does. Mapillary has one permanent verdict shape; Panoramax
has three, and two of them are wholesale failures wearing a per-pano face. A picture affirming a field of
view other than 360 is refused one at a time, but **323 of the 1,000 pictures in the Bayonne bbox are flat
92° photographs** — the only thing keeping them out of the corpus is that the app filters its own search to
360, which is a property of the layer above that this scraper cannot check. A missing `hd` asset is the same
shape one federated instance wide. If either ever goes wrong the candidates are shuffled, so the breaker
trips within about ninety panos on the first night and the night's message says so — instead of the city writing itself
off a third at a time, silently and permanently.

**GSV has a different breaker, for Google refusing the host** ([#162](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/162)).
Three consecutive GSV panos refused with a 429/403 or an interstitial (on a tile, or on the zoom probe) stop GSV images for the run, leave nothing ledgered, write the depth block latch, and exit nonzero. It is
not an entry in the table above and counts nothing the table counts; what it does and what to do about it are
in [Ops → When Google pushes back on the image phase](ops.md#when-google-pushes-back-on-the-image-phase).

Only a **success** resets the count — not a transient failure, and not a skip. See
[ops.md](ops.md#when-the-image-phase-stops-trusting-a-source) for why that distinction is the whole
difference between a breaker that fires and one that cannot.

[#113]: https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/113
[#166]: https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166

Where the reason lands: the night's message carries the count (`N failed` in the `IMAGEDOWNLOAD` line) and nothing
else, so from the mail alone an auth envelope and a network outage look the same. The envelope's `type`,
`code` and `message` are in `scrape.log` on the store, one line per pano.

Without the token, Mapillary panos are filtered out of the run rather than failed, and not ledgered, so a
run with the token picks them up. That used to be silent enough to miss; it is now reported as the condition
`mapillary-token-missing` with the count, which
[fails the night](#a-city-can-finish-ok-and-still-fail-the-night) (#161).

**Under cron, keep it out of the crontab body.** `crontab -l` output lands in backups, screenshots and
pastes, and the file itself outlives the person who wrote it. Put it in a mode-`600` file and let bash source
it for every line — the crontab sets `BASH_ENV`, cron propagates that into each job's environment, and
non-interactive bash then reads it. **These two lines have to sit above every job line**: Vixie/Debian cron
accumulates environment assignments as it parses the crontab top to bottom, so a `SHELL=`/`BASH_ENV=` placed
after the job lines takes effect for none of them — the same kind of silent no-op as a token that never
arrived, above.

```cron
SHELL=/bin/bash
BASH_ENV=/home/ubuntu/.scraper.env
```

```bash
# /home/ubuntu/.scraper.env — mode 600, owned by the cron user
export MAPILLARY_ACCESS_TOKEN='MLY|...'
```

`SHELL=/bin/bash` is load-bearing: under `/bin/sh` (dash) `BASH_ENV` is ignored and the token is simply
unset, which fails as a *quiet* filtering-out rather than an error. Verify with a throwaway crontab line
that echoes `${#MAPILLARY_ACCESS_TOKEN}` to a file — the length, never the value. The first Mapillary city is
measured in [reports/2026-08-11-mapillary-census.md](../reports/2026-08-11-mapillary-census.md).

**Panoramax (`panoramax`)** — the French open street-level imagery commons, run by IGN and OpenStreetMap
France, and the source behind Bayonne ([#110]). **Keyless**: no token, no account, nothing to configure or
keep out of a crontab. It is a *federation* — `api.panoramax.xyz` is a meta-catalog over instances that each
hold their own pictures — so the downloader resolves `GET /api/pictures/<uuid>` at the catalog and then
follows the `assets.hd` href to whichever instance holds the pixels (`panoramax.ign.fr` for Bayonne's own
survey, `panoramax.openstreetmap.fr` for contributor pictures on the same streets). The href is followed,
never built.

**Redirects are followed only to https URLs.** Since October 2026, `panoramax.ign.fr` redirects some hd
images to its file storage. The downloader follows up to `MAX_HD_REDIRECTS` (2) of them itself, rather than
letting `requests` follow any redirect anywhere (including the plain-http cloud metadata server). A redirect
it won't follow raises, and the pano is retried next run.

Ids are UUIDs, so a Panoramax city shards over at most 256 `<pano_id[:2]>` directories.

**What the ledger learns from Panoramax.** Three answers are permanent and write a `downloaded=0` row:

| Answer | Why it is a property of the picture |
|---|---|
| `404` at `/api/pictures/<id>` **carrying the catalog's own body** | The catalog does not have it. Measured 2026-09-08: `{"status": 404, "message": "Feature not found"}`, and both fields are required. Unlike Mapillary's 404 the body is not read for an auth signature — there is no token, so there is no "we are not allowed to see it" state to confuse with "it is not there" — but it is read for the affirmation itself, because the status alone does not say the *catalog* answered. `{"message": "Not Found"}` is what AWS API Gateway's HTTP API answers an unknown route with, and the usual shape of a hand-written JSON 404 |
| An item whose `field_of_view` is not `360` | It is a flat photograph, and this scraper stores equirectangular panoramas — see below |
| An item with no `hd` asset | The catalog affirms the picture, lists its renditions, and `hd` is not among them. Only a well-formed, **non-empty** assets block that does not offer `hd` — an empty block, or an `hd` entry whose href is missing, null or empty, is the catalog changing shape, and raises. Every picture measured in the Bayonne bbox carries `hd`, `sd` and `thumb` |

Everything else raises and is retried next run: any other status, a 404 without the catalog's own body, a
body that is not the item asked for, an error envelope on a `200`, an empty assets block, an `hd` href that
is missing, null, empty or not an absolute `https://` URL, and a `200` whose body is not a JPEG.

**Why the projection guard exists.** Panoramax is a commons, not a fleet: anyone can contribute, so a city's
bounding box carries other people's pictures too. Measured over 1,000 pictures in the Bayonne bbox
(2026-09-08), **323 were flat 92° photographs** rather than panoramas. Nothing downstream of the downloader
inspects projection — a flat JPEG saved as `<pano_id>.jpg` would be cropped with the equirectangular seam
modulo and look entirely plausible — so a picture is refused when its item *affirms* a field of view other
than 360. An item that states none is downloaded: absence of evidence is not a verdict. The full measurement
is in [reports/2026-09-08-panoramax-api.md](../reports/2026-09-08-panoramax-api.md).

Bayonne's frames are 5760×2880 and 5376×2688 — smaller than any GSV city's, and well under the
[#115](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/115) display-copy cap, so no sidecar
is written for them. Licence varies **per picture** (`etalab-2.0` and `CC-BY-SA-4.0` over the 1,000 measured; the catalog permits others);
carrying it beside the crops is [#111](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/111).

[#110]: https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/110

## `config.py`

| Setting | Meaning |
|---|---|
| `thread_count` | Tile fan-out for the image phase (default 8; handed to `sidewalk_panorama_tools.gsv_tiles` as `CONCURRENCY`). This is I/O-bound async work, so higher is faster up to your network's limit — test on your own connection. |
| `headers_list` | Real request headers, one picked at random per request. Add to it, edit it, or leave it. |
| `proxies` | Set to the `http://`/`https://` sentinel values to disable; otherwise fill in proxy details. |
| `depth_min_request_interval` | The **floor** on the gap between depth metadata requests (default `0.25` s) — the one setting that decides how aggressive this host can ever get, since nothing draws a shorter gap. A run opens at `depth_start_interval` (`1.0` s), or wherever the last run on the host earned its way down to, and decays towards the floor only on sustained clean requests; `depth_max_request_interval` (`30` s) caps the back-off. `0` disables the throttle but not the reaction to push-back. See [Depth maps](depth.md#being-a-good-citizen-of-googles-servers). |

## Related

* [Depth maps](depth.md) — the depth phase, the artifact format, and what the depth product is and isn't.
* [Ops](ops.md) — storage layout, the resume ledgers, the `log.csv` columns, and what a crashed run looks like.
* [Repairing `fover`-era panoramas](ops.md#repairing-fover-era-panoramas) — the downloader never revisits an image it already has, so a store scraped before the `fover` fix needs a deliberate pass.
* [Log analyzer](log-analyzer.md) — monitoring the nightly run across all cities.
