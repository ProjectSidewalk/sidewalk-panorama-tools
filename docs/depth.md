# Depth maps

> **Google's depth maps, not a model's.** This page is the depth data the scraper downloads with each GSV pano. The
> depth that sizes the AI crops is a different thing: a monocular estimate from Depth Anything V2, run on the label
> view, in the installable package ([docs/geometry.md](geometry.md#monocular-depth-and-the-crop--sidewalk_panorama_toolsmono_depth)).

`DownloadRunner.py` downloads a depth map for every GSV pano by default (`--skip-depth` turns it off), using
the [streetlevel](https://github.com/sk-zk/streetlevel) library to fetch Google's photometa response. Not
every pano has depth data — third-party and some older panos don't — so the phase saves it where available
and records the outcome either way.

**Depth is a GSV-only product, and the caller filters for it.** `DownloadRunner.run()` builds `gsv_panos`
— `source == 'gsv'` only — and hands the depth phase just those, so a Mapillary or Panoramax pano costs zero
photometa requests and never appears in `depth_log.csv`; there is no Google `pano_id` to ask about. The
filter is at the **call site**, not inside the phase: `gsv.download_depth_maps` has no source filter of its
own and its docstring says so ("Callers pre-filter to `source == 'gsv'`"). A future caller that hands it a
mixed corpus spends one photometa request per non-GSV pano. A city on another source therefore reports a depth phase that did
nothing, which is correct rather than a stand-down (see
[ops.md](ops.md) for how to tell the two apart).

The depth payload itself is decoded in-repo. Every streetlevel release through 0.12.13 misread a header byte,
which made its parser crash on the ~1% of panos whose zenith is a modeled surface (tunnels, overpass soffits).
0.13.0 fixed it ([sk-zk/streetlevel#45](https://github.com/sk-zk/streetlevel/pull/45)) and is the floor of the
pin. The payload is still decoded here because streetlevel does not expose the planes the artifact stores, and a
test holds the two decodes equal on that class of pano
([the 0.13.0 report](../reports/2026-11-17-streetlevel-0.13.0.md)).

> **Read [What the depth product is (and isn't)](#what-the-depth-product-is-and-isnt) before building
> anything on this.** It is Google's plane-based model of the scene, not a measurement of it.

## The artifact

Written next to the pano's `.jpg`, at `<first-2-chars-of-pano-id>/<pano_id>.depth.npz`. Load it with numpy:

```python
import numpy as np
d = np.load("aB/aBcDeF....depth.npz")
d["depth"]           # float32 (height, width), typically 256x512; metres from the camera; -1 = no plane
d["plane_indices"]   # uint8 (height, width): index into the plane list; 0 = no plane (exactly where depth is -1)
d["planes_n"]        # float32 (P, 3): plane normals, verbatim from Google's payload (pano-local frame)
d["planes_d"]        # float32 (P,): plane offsets; a plane is {p : p·n = d}, so its perpendicular camera distance is |d| / ||n||
d["heading"]         # camera heading in radians (NaN if Google omitted it); likewise d["pitch"], d["roll"]
d["format_version"]  # 3; version 2 lacked the three plane fields; absent means pre-mirror-fix (see below)
```

The cropper's opt-in tilt correction reads `pitch` and `roll` from here for a pano with no 2019-22 `.xml`
beside it, and skips the pano as `no_pose` when either is missing or NaN
([docs/cropper.md](cropper.md#the-tilt-correction-opt-in-191)).

**The array shares the JPEG's orientation** — column 0 of `d["depth"]` is the leftmost column of the pano
image. streetlevel's decoder delivers the payload x-mirrored relative to the imagery; we flip it back on
write, and contract tests pin the decoder's end-to-end output orientation (both the ray-direction formula and
the write order) so an upstream change fails CI instead of silently re-mirroring new artifacts
([#58](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/58)). **An artifact with no
`format_version` field predates that fix and is horizontally flipped** — see [Migrating a pre-v2
store](#migrating-a-pre-v2-store).

### Sampling depth under a label

```python
col = int(pano_x / pano_width * d["depth"].shape[1]) % d["depth"].shape[1]
row = min(int(pano_y / pano_height * d["depth"].shape[0]), d["depth"].shape[0] - 1)
meters = d["depth"][row, col]
```

Truncation, not `round()`: each depth pixel covers a *range* of pano columns, and flooring picks the pixel
containing the position, where rounding would pick the pixel whose edge is nearest — a systematic half-pixel
shift. The payload is angular (~0.7°/pixel; the horizon at θ = π/2 falls midway between the two middle rows,
not on a single row), so this scaling works at any pano resolution.

**Tilt caveat.** On a tilted GSV pano the planes, and so this raster, are in the rig frame of the npz's own
`pitch`/`roll`, while a label's stored `pano_y` is gravity-levelled
([#54](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/54)'s F1 and endpoint C). Sampling at
the stored pixel lands off by the tilt at the label's bearing, a few rows on a 3° pano; sample at
`pano_pose.corrected_pixel(...)` under the npz's pose instead. The cropper's opt-in
[`--sizing-rule v3-depth`](cropper.md#sizing-rule-v3-depth-opt-in-180) is the in-repo consumer that does, and
it also shows the other two traps: `-1` is finite, so "finite" must mean `depth > 0`, and only format 3 has the
plane fields that tell ground from a facade.

**Frame caveat.** `pano_x` and the pano raster are both *heading-centred*: column 0 sits at compass bearing
`pano_yaw − 180°`, the vehicle's forward direction at image centre. The legacy pre-evolution-179 `sv_image_x`
is *north-referenced* (`sv_image_x / 13312 × 360` is a true compass bearing). Mixing the legacy value with the
raster or this array displaces a label by up to half a panorama — and by nothing at all on a pano that happens
to face south, so a one-example sanity check can pass on the wrong convention.

### The plane fields

The plane fields ([#56](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/56)) are the raw
material for per-pano **camera height** and **ground tilt**. Google's depth is plane-based, and `depth` is
derived from the planes via

```
depth[r, c] == |planes_d[i] / (v(r, c) · planes_n[i])|     for i = plane_indices[r, c] > 0
```

where `v(r, c)` is the unit ray at `θ = (h−r−0.5)/h·π`, `φ = (w−c−0.5)/w·2π + π/2`. That identity is
CI-tested and is the operational definition of the normals' frame: `plane_indices` shares `depth`'s
row/column order, and the normals are untouched by the mirror fix. The writer also refuses to emit an
artifact whose `plane_indices == 0` mask doesn't match its `depth == -1` mask, so the correspondence holds by
construction rather than by assumption.

`downloaders/gsv.py` ships the reference derivations, `ground_plane_from_artifact(d)` and
`camera_height_from_artifact(d)` (its `|d| / ||n||`, sign-insensitive):

```python
from downloaders.gsv import camera_height_from_artifact
height_m = camera_height_from_artifact(d, default=2.5)  # per-pano camera height above the modeled ground
```

The ground plane is picked as the near-horizontal plane that most of the pano's *below-horizon* pixels land
on — rows from `(h+1)//2` on, which are exactly those with `θ < π/2` (plain `h//2` for the even heights every
real raster has). Both halves of that rule matter: ranking on verticality alone lets a few pixels of an
overpass soffit or tunnel ceiling — flatter than any real cambered road — outrank tens of thousands of pixels
of actual road, and the returned "camera height" then silently becomes the height of the ceiling. When no
plane below the horizon qualifies, the helpers return `None` (or your `default`) rather than a confident
wrong answer.

## The ledger

`depth_log.csv` is an append-only `pano_id,status` ledger of **resolved** outcomes:

| status | meaning |
|---|---|
| `saved` | artifact written |
| `unavailable` | pano gone from Google, or no depth payload — permanent and expected |

Ledgered panos are never re-requested. Transient network failures are *not* ledgered, so they retry on the
next run. **The artifacts on disk are the ground truth** — deleting the ledger is safe and just makes the next
run re-check everything; existing artifacts are re-registered without re-downloading.

A damaged ledger costs as little as it can, and never the run
([#189](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/189)). A torn row (a crash
mid-append) is skipped, so that one pano is re-checked. A byte that is not UTF-8 is replaced rather than
raised, NULs - the zero-filled residue a crash most often leaves - are stripped before `csv` sees them (Python
3.10 refuses a line holding one), and a stray `"` is an ordinary character (the ledger is read with
`QUOTE_NONE`; the writer never quotes), so each costs only its own row. A field longer than
`csv.field_size_limit()` makes the file unparseable: the depth phase then sits the run out under the `depth-ledger-unusable` condition — the same as a
ledger it cannot open — rather than re-request every pano after the bad line, and the image phase runs as usual.
Nothing moves or truncates the file; [the repair is a hand edit](ops.md#repairing-a-ledger-the-phase-cannot-read).

## Migrating a pre-v2 store

Any store scraped before the [#58](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/58) fix
holds x-mirrored artifacts, and the scraper will never correct them on its own — existing artifacts are never
re-fetched or rewritten. `migrate_depth_artifacts.py` fixes them offline: it scans a storage root, flips every
artifact whose `format_version` is missing or below 2, and stamps it, leaving v2 artifacts byte-for-byte
untouched. It is idempotent, so re-running on a healthy store is a no-op. The production store has never
needed it, since it held no depth artifacts at all before the v3 writer's first run (below). The script stays
as a safety net for dev and test stores.

```bash
python3 migrate_depth_artifacts.py /path/to/storage --dry-run   # count pre-v2 artifacts, change nothing
python3 migrate_depth_artifacts.py /path/to/storage             # rewrite them in place
```

There is **no offline migration from v2 to v3**: the plane fields v3 adds were never stored by the v2 writer,
so they can only come from a re-fetch. A v2 artifact reaches v3 by deleting the artifact *and* its
`depth_log.csv` row, which makes the next run re-request it. The plane fields cost roughly 10–30 KB per pano
on top of v2's 50–200 KB.

Only pre-[#56](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/56) dev and test runs ever
produced a v2 artifact. The depth phase's first production run was a 500-pano `west-chester-pa` canary on
2026-09-06, the day it went live fleet-wide ([#43](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/43)).
Before it the store held **zero** `depth_log.csv` files and **zero** `.depth.npz` artifacts, the scraper host
had just been pulled to `master`, and the canary's artifacts read back as `format_version` 3, so every artifact
the production store holds is v3. That rests on the store, not on the v3 writer's 2026-08-07 merge date: as
late as 2026-08-29 production was still running a build older than that merge.

## Runtime budget

The depth phase runs after the image phase and the two share one `--max-runtime`. `--min-depth-runtime`
reserves the tail of that budget for depth whenever the ledger shows unresolved work; `--max-depth-requests`
caps the phase's request volume during backfill. The exact semantics, and the three ways the reservation can
surprise you, are in [Downloader → How the two phases split the budget](downloader.md#how-the-two-phases-split-the-budget).

## Being a good citizen of Google's servers

The phase is serial — one metadata request in flight at a time, unlike the image phase's `thread_count`
fan-out — and on top of that:

* **Requests stop when Google pushes back.** The photometa endpoint doesn't answer scraping pressure with an
  HTTP 429; it serves (or redirects to) a captcha/consent interstitial carrying a 200, which would otherwise
  look identical to one pano having a bad payload. A response hook spots those, and the phase stops for the
  run rather than spending the rest of its budget on a wall. Exhausting the retry policy against **429** is
  treated the same way, as is giving up on an interstitial URL at any status. A run of 5xx answers that
  exhausts it is Google being ill, not refusing us: each exhausted request (6 HTTP requests and about 30 s
  inside urllib3's retries) counts as an ordinary network failure towards the breaker below, and it never
  latches or forfeits the pace
  ([#177](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/177)). A 5xx that a retry got
  past, so that the request then succeeded, is the exception: the pacer reads it as Google's push-back and
  forfeits the standing the next run would inherit, as it does for a 429 (kept that way deliberately).
* **A circuit breaker** stops the phase after 25 consecutive transient failures, with escalating back-off
  (30 s / 2 min / 5 min) before it gives up. Nothing is concluded from a trip — every unresolved pano simply
  retries next run — but the run prints a loud warning breaking the failure streak down by cause (e.g.
  `24 storage, 1 network`) and naming the last error. Storage failures (a full or unmounted store) count
  toward the breaker too but skip the back-off — waiting cannot un-fill a disk — so read that breakdown before
  assuming a Google rate limit: `[Errno 28] No space left on device` points at the store, not the network. A
  run that stops on its `--max-runtime` or `--max-depth-requests` budget (or finishes its list) after failures
  prints a warning with the last error too, so a store that fills mid-run can't hide behind a budget stop.
  At about 30 s per exhausted request, a 5xx storm inside a 12-minute slot meets the budget long before 25
  failures, so a run of at least 5 network failures (the back-off's first step) still going when a budget
  stops the phase is booked as the breaker too, with the token `ended_on_budget` in its breakdown (e.g.
  `7 network; ended_on_budget`). A list that runs out mid-streak is not booked. The floor counts failures,
  not time: an outage where photometa does not answer at all costs up to ~211 s per failure (connect
  timeouts and retries), so a slot ends at about 4 and that outage is not booked. A back-off that would
  reach the end of `--max-runtime` stops the phase there instead of sleeping; a request already in flight
  can still run past it.
  A refusal, a stand-down on the latch and a tripped breaker (including an `ended_on_budget` one) are each
  also a [condition that fails the night](downloader.md#a-city-can-finish-ok-and-still-fail-the-night)
  (#161), so the nightly alarm fires on them; a budget stop after scattered failures is not one.
* **The pacing is adaptive** ([#43](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/43)).
  A run opens at `config.depth_start_interval` (1.0 s), **doubles** on any sign of push-back, and earns its way
  back down towards `config.depth_min_request_interval` (0.25 s) by a factor of 0.8 only after 200 consecutive
  clean requests. The gap actually slept is drawn `uniform(interval, 2 × interval)` — full-width, so there is
  no fixed cadence to key on. The previous scheme was `interval + uniform(0, 0.25 × interval)`, which is a
  near-constant rhythm.
  * **The floor is the one knob that matters.** Nothing ever draws a gap shorter than it, so
    `depth_min_request_interval` alone decides how aggressive this host can get. This is bounded exploration,
    not a rate finder hunting for the limit. The 0.25 s default is the pace the
    [2026-08-09 photometa census](../reports/2026-08-09-photometa-census.md) ran 1,360 requests at with no
    push-back — the fastest rate this repo has live evidence for.
  * **Push-back means more than a 429.** urllib3 retries 429/5xx *inside* the adapter, so a retried status
    never reaches a response hook and one that exhausts the policy raises `RetryError` instead of returning.
    What the observer actually keys on is the **retry history** of a response that eventually succeeded:
    Google made us try again. That is the earliest warning available, and reacting to it is the whole point
    of pacing rather than only stopping at the point of refusal.
  * **Setting the floor to 0 disables the throttle, not the reaction.** A back-off from 0 would stay 0, so a
    push-back always lands on at least `DEPTH_PACE_MIN_BACKOFF` (1 s).
  * **Back-offs are per-process; earned speed is per-host.** Every city is its own process, and a fresh
    pacer opens at `depth_start_interval`. Since 2026-09-09 the interval and clean streak a run *earns* are
    written to local disk (`--depth-pace-state` overrides the default, which sits beside the **default**
    block latch — moving the latch with `--depth-block-latch` does not move this file, so a host that needs
    both off `/tmp` passes both flags) and the next run on the host opens there — never slower than the
    opening interval, never faster than the floor, and clamped to the current config so a raised floor wins
    over old evidence. A file older than a day, unparseable, non-numeric or `NaN` is ignored, as is one
    nothing can parse at all — every doubt resolves towards *careful*, the opposite direction from the
    latch and for the same reason.
  * **Only Google forfeits the standing.** A back-off is deliberately not carried across runs, and neither
    is the *reason* for one unless Google itself supplied it. This is the block latch's rule — *"only a
    blocked stop latches; the breaker counts storage failures, and a full disk is not Google"* — applied
    to the pacer, not a second convention. `on_pushback` is also fed by the phase's network arm (a DNS blip,
    one connection reset, a non-JSON body) and by its unexpected arm, which catches the `DepthPayloadError`
    raised for a pano carrying depth but no planes. Each of those slows *this* run down, which is right and
    cheap, and leaves the host's file alone: candidates are shuffled, so one malformed pano in 1.43 M is met
    at random, and forfeiting there would hand the next 51 cities a 1.0 s opening interval — seven decay
    steps, about 2.4 twelve-minute slots, to earn back. A push-back **status**, a retry history that **holds one**, or an
    outright refusal does forfeit it, at once. A retry history made of connect or read errors — a DNS
    lookup on the box that failed and then succeeded, one reset, a read timeout — is the box's evidence,
    not Google's: it backs *this* run off and leaves the file alone, exactly as the same error does when it
    exhausts every retry and reaches the phase's network arm.
  * **The standing is what was *earned*, not the live gap.** The two are different numbers: a local back-off
    widens the gap without touching the standing, and the decay steps that walk it back are re-earning
    ground the host already held rather than new evidence. The clean streak rides with the interval it was
    earned at — persist one without the other and 190 observations Google gave at 2 s spacing would
    justify a speed-up at 1 s.
  * **Zero requests is zero evidence.** A phase that made no requests — a Mapillary-only city, a
    fully-backfilled one, a run whose image phase already spent `--max-runtime` — writes nothing at all,
    not even a fresh timestamp. Otherwise 52 nightly no-ops would keep refreshing a freshness window that
    then never expires. The write runs on the way out of the phase *however* it ends — a run the queue
    stops with SIGTERM, or an operator's Ctrl-C on a manual backfill, keeps the streak it had built up,
    since the decay steps are already on disk the moment they are earned.
  * **One process at a time spends it.** The phase holds an advisory lock (`<state file>.lock`) for its
    whole duration. `scrape_queue.py` serialises the fleet, but its lock guards the *queue*, not this host's
    depth rate, and a manual backfill alongside the nightly window is a documented workflow. A phase that
    cannot take the lock still does all of its work — it just opens at `depth_start_interval` and
    remembers nothing, which is the pre-2026-09-09 behaviour, and says so with a `WARNING` on stdout.
    Without it, two overlapping processes would both open at the floor and double the rate Google sees at
    precisely the moment the "one city at a time" assumption is violated. One edge is left open on purpose:
    a locked-out phase that Google then refuses writes the block latch (which stands the whole host down)
    but cannot forfeit the holder's standing. The holder is asking from the same address and meets the same
    refusal, so it forfeits for itself.
* **A refusal is remembered across runs — the block latch.** Standing down for the *run* is not enough when
  the fleet is 52 cities through one queue: each would rediscover a live block with fresh requests aimed at
  the endpoint that just refused us, which is how a soft refusal is escalated into a ban that stops the image
  phase too (tiles leave the same IP). So a blocked stop writes a timestamp file, and any depth phase starting
  within `DEPTH_BLOCK_LATCH_HOURS` (6) skips itself entirely, at zero requests, with a `WARNING` on stdout.
  * **Only Google's refusal latches: a depth blocked stop, the image phase's push-back breaker, or a photometa
    refusal in the image phase.** The
    circuit breaker counts storage failures too, and a full disk says nothing about Google. The image phase
    writes the same latch (and forfeits the earned pace) when three GSV panos in a row are refused with a
    429/403 ([#162](ops.md#when-google-pushes-back-on-the-image-phase)): tiles and photometa leave the same IP,
    so the same run's depth phase stands down at zero requests rather than walk into the refusal again. The
    image phase also *reads* it, but only as probation: while it is fresh, one refused GSV pano (not three)
    stops images. It never stands images down on read, because the depth phase latches after a single
    photometa refusal and one interstitial must not stop fifty cities' images for six hours.
  * **It lives on local disk** (`--depth-block-latch` overrides), *not* the pano store: the storage directory
    a run is given belongs to a single city, so a latch there could not be cross-city even in principle, and
    what is being remembered is this host's standing with Google. Same reasoning as `scrape_queue`'s lock.
  * **Every ambiguous latch resolves towards scraping.** Missing, unparseable, or dated implausibly far in the
    future all mean "not blocked" — a latch nobody can read must never be able to stand the whole fleet's
    depth phase down indefinitely.
  * **The image phase shares it ([#74](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/74)).**
    Since #74 the image phase makes one photometa request per *new* GSV pano, without the depth payload, to
    read the pano's zoom levels instead of probing two tiles. It reads the latch before each such request and
    skips photometa while one is fresh (falling back to the tile probe), and a refusal met there writes the
    latch itself — so the depth phase later in the same run stands down at zero requests — and forfeits the
    pacer's earned standing, as a depth-phase refusal does. A *refusal* is drawn on the push-back breaker's
    line: a 429 or 403, an interstitial, or the session hook's `DepthBlockedError`. A 5xx storm that exhausts
    the photometa session's retry policy is weather, not a refusal: it counts as an ordinary photometa failure
    (three in a row and photometa is not asked again that run) and latches nothing. The depth loop splits on
    the same predicate (#177). Both image-phase writers
    go through `gsv.record_google_refusal`, and the WARNING says whether the latch was actually written. The image phase shares the latch, **not the
    pacer**: a new pano's photometa request is normally followed by a 28–512-tile fan-out, so it runs far
    below the depth phase's opening rate. A refused pano has no fan-out, but refusals are expected at close to
    zero a night. `--depth-block-latch` moves the latch for both phases, and within the image phase photometa
    and the push-back breaker are held to the same path (`gsv.image_host_state_paths`).
* **Sizing, and the thing that actually decided it.** A photometa request measures **0.077 s median** from
  the production box, so the raw request cost of the 1,433,104-pano corpus is nothing like the "inherently
  multi-month job" this page used to claim — and that claim was the stated reason for leaving pacing off.
  What set the backfill's length in its first three nights (2026-09-06 to 09-08) was the **ramp**: every
  city run started a fresh pacer at 1.0 s, reaching the 0.25 s floor takes seven decay steps — **1,400 clean
  requests, about 20 minutes** — and no 12-minute slot got there, so a city that used its whole slot made a
  median of **585.5** requests at **1.23 s** each (`reports/2026-09-09-depth-backfill-first-nights.md`, which
  lands with [#126](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/126)). That is the
  regime this table describes:

  | per-city slot | window for all 52 | requests/city | requests/night | nights for 1.43 M |
  |---|---:|---:|---:|---:|
  | 10 min | 8.7 h | 463 | 24,076 | 60 |
  | 12 min | 10.4 h | 588 | 30,576 | 47 |
  | 15 min | 13.0 h | 824 | 42,848 | 33 |

  The last column is a fleet *average*, and it hid the number that matters: the fleet finishes when its
  slowest city does, and at its own 582 a night chicago-il (269,581 unresolved) was 463 nights out,
  kaohsiung-tw 350, seattle-wa 307 (the same report). So the ramp *was* the binding cost, and this page's
  old advice applies: the pacer now
  persists what it earns across runs the way the latch persists a refusal (the bullet above). At the floor
  from the first request, a 12-minute slot is ~1,900 requests rather than ~586, and the per-city ETAs above
  divide by about three. What remains is the slot itself — the queue's window is spent on a fixed 12 minutes
  per city whether or not the city has work — and that is the queue's problem to solve, not the pacer's.
  Either way it is cheap to get wrong slowly: panorama retirement was measured at ~0.3% of survivors per
  28 days ([2026-09-06 decay report](../reports/2026-09-06-photometa-decay.md)), so a month of backfill
  costs about a third of a percent of the depth still reachable.

## Ops notes specific to depth

* **Depth ignores `--all-panos`.** The image phase only downloads labeled panos unless you pass that flag, but
  depth always covers every GSV pano the server knows about — including ones nobody has labeled, and ones
  whose image download failed or was never attempted. It costs one metadata request per pano either way, and
  the goal is depth for the whole corpus. So the depth phase's pano count is normally larger than the image
  phase's; both are printed at startup.
* **Unresolved panos are shuffled each run.** Iteration order is otherwise stable, so a cluster of panos that
  fail every time would monopolise `--max-depth-requests` run after run and the backfill would never reach
  anything behind it.
* **The depth failure count in `log.csv` is not an alert signal.** It includes `unavailable` — a permanent,
  expected, non-actionable outcome — so the first backfill runs show large failure numbers that are entirely
  normal. The success/failure/unavailable split is printed to stdout and `scrape.log`; the row has no
  separate column for it. What the row does carry, since [#124](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/124), is the **corpus size** (field 19), so
  the [log analyzer](log-analyzer.md#the-depth-backfill) can report how far along each city is and when it
  will finish. Its *size* is not a signal, but a phase whose requests are **all** failures is: the analyzer
  reports several nights of requests with no save, and at CRITICAL when those failures are being ledgered as
  `unavailable` — see [When the depth phase saves nothing](ops.md#when-the-depth-phase-saves-nothing).
* **Storage or ledger write failures** (a full or unmounted store) are treated as transient per-pano failures
  and retried next run — the phase deliberately never lets them escape.

## What the depth product is (and isn't)

The depth map is Google's plane-based encoding decoded to a per-pixel distance grid — and it is **not a
measurement of the scene**. Analysis of 409 payloads
([label-latlng-estimation#9](https://github.com/ProjectSidewalk/label-latlng-estimation/issues/9)) shows a
constructed model of terrain plus extruded building footprints: >99% of pixels lie on near-flat or
near-vertical surfaces, with none of the intermediate slopes (car roofs, tree canopy, pitched roofs) a real
reconstruction would have. Consequences for anything built on it:

* **Vehicles, people, and vegetation are absent.** A ray aimed at a parked car passes through it and returns
  the ground behind — a distance *overestimate* that can't be detected from the depth alone, only from imagery.
* **Under a label, depth is close to plain trigonometry** — ~91% of ground pixels fall within 1 m of
  `camera_height / tan(depression)`. The payload's added value is terrain relief and rays that hit a facade.
* **Curb ramps sit ~0.15 m above the modeled road surface**, so rays overshoot them by roughly 0.5 m at
  typical label distances. That's a bias, not noise.
* **`-1` means "no plane"** — sky *and* anything unmodeled. It is not "very far away".
* **Building geometry drifts between captures** (facades from re-captures of the same street differ by a
  couple of metres), so don't treat facade distances as survey-grade.

A live census of what fraction of labeled panos still serve a payload at all is in
[reports/2026-08-09-photometa-census.md](../reports/2026-08-09-photometa-census.md).
