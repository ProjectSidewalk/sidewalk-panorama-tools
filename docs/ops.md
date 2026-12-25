# Ops — the store, the ledgers, and the run log

What a nightly `DownloadRunner.py` run leaves behind, and how to read it. For monitoring across all cities,
see the [log analyzer](log-analyzer.md).

## Storage layout

Everything lives under the storage root, sharded by the first two characters of the pano id:

| Path | What |
|---|---|
| `<pano_id[:2]>/<pano_id>.jpg` | Stitched panorama |
| `<pano_id[:2]>/<pano_id>.depth.npz` | [Depth artifact](depth.md#the-artifact) |
| `<pano_id[:2]>/<pano_id>.w8192.jpg` | [Display copy](#display-copies-of-wide-panoramas) of a panorama wider than 8192 px. **No longer written automatically** — see that section |
| `<pano_id[:2]>/<pano_id>.native` | [Kept larger original](#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records) of a GSV pano Google serves larger than the app records (#185); a JPEG, **not** a panorama. Written only while its switch is on, and it ships off |
| `pano_id_log.csv` | Per-pano image ledger: `pano_id,downloaded,fetched_at` (rows written by a build older than #129 — on the production store, before 2026-09-17 — have no `fetched_at`) |
| `depth_log.csv` | Per-pano depth ledger: `pano_id,saved\|unavailable` |
| `log.csv` | One 20-column row per run |
| `scrape.log` | Rotating run log (10 MB × 3) |
| `refetch_log.csv` | Ledger for the [`fover` repair pass](#repairing-fover-era-panoramas), if one has run here |
| `refetch.log` | That pass's rotating log |

One file lives at the **store root** rather than inside a city: `scrape_queue.log`, the
[queue driver](downloader.md#nightly-deployment)'s own rotating log. It records what ran last night, in what
order, in which [pass](downloader.md#extra-passes) and how long each city took — which no per-city log can,
because none of them can see the ring.

`scrape.log` lives here rather than in the working directory on purpose: cron runs the scraper from whatever
directory it likes, and a relative path scatters every per-pano failure detail somewhere nobody looks.

### Display copies of wide panoramas

> **Switched off 2026-09-09.** `WRITE_DISPLAY_COPIES` in `downloaders/common.py` is `False`, so neither
> downloader writes a display copy any more. Two writers remain, both narrow: `downscale_panos.py`, which
> only runs when a person runs it, and `refetch_panos.py`, which **refreshes a copy already on the store
> after a swap but never creates one**, and deletes it if that refresh fails
> ([why](#a-repaired-panoramas-copy-is-refreshed-never-created)).
> **Why the feature is off**, and why the code is kept rather than reverted, is
> [directly below](#why-it-is-off-2026-09-09). Read that before turning it back on.

A display copy is a stored panorama re-encoded at the width a viewer can texture, written beside the native
file as `<pano_id>.w8192.jpg`. #115 built it on the premise that Pannellum renders an equirectangular image
as **one WebGL texture**, so 8192 px — a common `MAX_TEXTURE_SIZE` — was the ceiling and every wider panorama
(newer GSV imagery is 16384 × 8192, Richmond's Mapillary imagery 11000) was displayable only through a copy.

#### Why it is off (2026-09-09)

Four measurements, none of which were available when #115 was written:

* **Pannellum's ceiling is `2 × MAX_TEXTURE_SIZE`, not `1 ×`.** It uploads an equirectangular image as two
  half-width textures, so its own refusal test is `max(width/2, height) > MAX_TEXTURE_SIZE` and its error
  reports the maximum as `2*L`. **A device advertising 8192 renders a 16384-wide panorama** — exactly the
  widest frame GSV produces and exactly what the store holds. #115's premise was wrong by a factor of two,
  and so was the `pano.downscaled.max-width` comment in the web app it was copied from.
* **Measured on real phones**, not inferred: iPhone 13 Pro reports 16384 (ceiling 32768), Pixel 7 Pro
  reports 8192 (ceiling 16384). Both really hold 2 × 8192² RGBA — 512 MiB, in 380 ms and 486 ms.
  *(If anyone re-runs this: `texImage2D(…, null)` returns in ~1 ms because drivers only reserve address
  space. Write every row with `texSubImage2D` and then `gl.finish()`, or the probe proves nothing.)*
* **The demand does not justify a derivative.** Across the five largest production cities the store holds
  140,599 wide panoramas whose imagery has expired at Google — the only ones ever served from the store —
  and they were viewed **29 times in ninety days**. That is about **4,850 copies cut per copy looked at**,
  against a backfill estimated at **6.4 TB and ~8 days**.
* **The population that genuinely cannot render 16384 is ~50 users a year**, on 365 days of production
  analytics: Nexus 5 / 5X on Adreno 330/418, ~2.2% of mobile users and ~0.1% of all traffic. iOS needs no
  copy at all (A9 and later report 16384).

The web app now cuts the copy **on demand**, at the width the client asks for
([SidewalkWebpage#5256](https://github.com/ProjectSidewalk/SidewalkWebpage/issues/5256)), using
`ImageReadParam.setSourceSubsampling` so the reduction happens inside the JPEG decode: **~105 MB of heap and
~2.0 s**. The strip-read code it replaced needed **~400 MB of heap and ~10 s** per panorama inside a 1.5 GB
web-app heap, which is what OOM-killed production JVMs
([SidewalkWebpage#5239](https://github.com/ProjectSidewalk/SidewalkWebpage/issues/5239)) — so the "Java's
ImageIO has no DCT-domain scaling, therefore the derivative belongs with the scraper that already holds the
full raster" half of #115's rationale is retired too.

**Why the code is kept rather than reverted.** The margin it was built for is real and is exactly **zero**:
`16384 = 2 × 8192`, and GSV has already widened its frames once (13312 → 16384). The day it widens again,
every 8192-class GPU — every Mali-G710-era Android, which is most of the non-Apple fleet — stops rendering
stored panoramas natively, and the affected population jumps from ~2% of mobile to most of Android. **This
repo is the only place that sees GSV's reported frame width at the moment it changes**
(`downloaders/gsv.py::resolve_frame`), and it now says so when it does — see
[the width tripwire](#the-width-tripwire) below. So the switch stays one line away rather than in the history.

#### The width tripwire

[#121](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/121). Every downloader warns when a
source hands it a panorama **wider than `VIEWER_MAX_PANO_WIDTH` (16384)** in `downloaders/common.py`. It should
never fire: 16384 is GSV's widest frame today and the fleet's normal, so 16384 itself is silent and 16385 is the
first width that warns.

* **Where it looks.** GSV: in `resolve_frame`, on the width `/adminapi/panos` reports, before any request
  is spent, so a photometa request or probe that then fails cannot swallow it (`refetch_panos.py` reaches it through `resolve_zoom_and_dims`, so a
  repair pass warns on a stored frame that wide too — but there the line lands in that pass's **`refetch.log`**
  and its stdout, not in `scrape.log`, and keeps the `IMAGEDOWNLOAD:` prefix in the middle of the pass's
  `REFETCH:` narrative, so grep a refetched store's `refetch.log*` as well). Mapillary and Panoramax: on the downloaded JPEG's own
  header, after the file is in place — the width of the file actually stored, which is what a viewer is
  handed, rather than anything either source's metadata says.
* **Never a gate.** It does not refuse, alter or delay a download and writes nothing to the store.
* **Both channels, one line per wide pano**, each carrying the whole message: `IMAGEDOWNLOAD: <source> pano
  <id> is <width> px wide, over the viewer ceiling of 16384 (#121) …` in that city's `scrape.log` at
  `WARNING` (`refetch.log` for a repair pass, above), and the same text after `IMAGEDOWNLOAD: WARNING -` on
  stdout. The line's own remedy is deliberately only a pointer — verify the width, then budget the disk
  before any sweep, and read **When it fires** below — because the steps end in a fleet-wide sweep and
  a line acted on alone would skip the budget. No once-per-run latch, deliberately:
  stdout already carries one `Processing pano` line per pano attempted, and the alarm wrapper
  [cuts the middle](#hearing-about-a-bad-night) of a long night's output, where a single announcement is the
  line most likely to be lost.
* **It alarms once per host, then only warns** (decided on
  [#153](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/153), 2026-09-26). Production runs the
  queue under `cron_notify.py --only-on-failure`, so a warning alone reaches no one on a night that exits 0.
  Failing *every* run that sees a wide frame would reach someone, and then keep the city red every night after,
  since Google does not un-widen, hiding any real failure behind a known one. So the **first** `DownloadRunner`
  run on a host to see a frame over the ceiling prints `WIDTH ALARM (#121): …` on both channels, creates a
  latch file and **exits 1**, so the queue books a failed city and the alarm is delivered. Every later run finds
  the latch and prints only `… already alarmed on this host (latch <path>), so not failing the run.`

  * **The latch** is `sidewalk-width-ceiling-alarmed` in the system temp directory, or `--width-alarm-latch
    PATH`. It is on local disk, beside the depth block latch, because a wider frame is a fact about Google
    rather than one city: a per-city latch would alarm once per city. Its content is the UTC time of the first
    sighting, and it is never rewritten. A reboot removes it, and so does Ubuntu 24.04's `/tmp` cleanup once it
    is 30 days old; the next sighting then alarms again.
  * **Delete it to re-arm** — after acting on an alarm, say, so the next change reaches you too.
  * **A latch that cannot be written fails every run** that sees a wide frame, with the path in `scrape.log`:
    a latch nobody can write must not swallow the one alarm it exists for.
  * `refetch_panos.py` warns through the same seam but never arms the latch or changes its exit code; a repair
    pass is run by someone watching it.

  The per-pano lines are still there afterwards, so to find which stores have seen one:

  ```bash
  grep -ls "over the viewer ceiling" */scrape.log* */refetch.log*
  ```

  (the `*` after `.log` takes in the rotated `.1`–`.3` files; `-s` quiets a store with no `refetch.log`).
* **Not a `log.csv` column, and so not a log-analyzer rule — on purpose, not an oversight.** `log.csv` is a
  fixed set of positional fields that the analyzer and other tooling read by position, and #121 asks for any
  persisted width to be proposed there first. The [log analyzer](log-analyzer.md) reads nothing but `log.csv`,
  so without a column there is nothing for a rule to read. Don't file the missing rule as a gap; propose the
  column.
* **Why 16384, and why it is not `2 × DOWNSCALED_MAX_WIDTH`** although it equals that today: the ceiling is
  what 8192-class GPUs can texture (2 × 8192, [above](#why-it-is-off-2026-09-09)); the display-copy cap is how
  wide a copy to write, a separate choice that can be lowered to save disk without changing what any device
  renders. A test pins that the ceiling is not written in terms of the cap.

**When it fires.** First check it is real: the width is in the line, and `jpeg_dimensions` on the stored file
confirms it. Then:

1. Set `WRITE_DISPLAY_COPIES = True` in `downloaders/common.py`. It is a code change on purpose, and
   `TestTheSwitch::test_the_shipped_default_is_off` pins the shipped `False`, so that test changes in the same
   commit, saying why. **The downloaders' hook has no floor:** from then on every newly downloaded panorama
   wider than `DOWNSCALED_MAX_WIDTH` (8192) gets a copy, not only the ones over the ceiling, so new scrapes
   grow the store at the full +63% below even though step 2 does not.
2. Run `python3 downscale_panos.py <storage-dir> --min-width 16384 --dry-run`, then again without `--dry-run`,
   on each affected store ([by hand](#running-the-sweep-by-hand)). That writes copies for the frames **over
   the ceiling only**, the ones 8192-class GPUs cannot render, and reports every other panorama over the cap
   as `under --min-width` without touching or even reading its copy ([#160](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/160)).
   Only if you mean to restore copies for everything over the cap as well, run it again without
   `--min-width` — and **budget the disk before you do:** that sweep writes a copy for every panorama wider
   than `DOWNSCALED_MAX_WIDTH` (8192), which is nearly every modern panorama, so it is the fleet-wide +63%
   below, not a copy of the new frames alone.
3. Tell the web app's maintainers: the on-demand downscale
   ([SidewalkWebpage#5256](https://github.com/ProjectSidewalk/SidewalkWebpage/issues/5256)) absorbs a wider
   frame silently at a cost per view, and its `pano.downscaled.max-width` has to agree with
   `DOWNSCALED_MAX_WIDTH` for it to find the copies.

#### Running the sweep by hand

```bash
python3 downscale_panos.py <storage-dir> --dry-run          # count the missing copies, write nothing
python3 downscale_panos.py <storage-dir>                    # write them
python3 downscale_panos.py <storage-dir> --max-runtime 240  # a nightly-sized slice; the rest report as unreached
python3 downscale_panos.py <storage-dir> --min-width 16384 --dry-run  # only frames over the viewer ceiling (#121)
```

`--min-width PX` ([#160](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/160)) limits the
sweep to panoramas **wider than** `PX`: one over the cap but at or below it is counted as `under --min-width`
and its copy is never read, so it is reported neither as written nor as already having a copy, whatever is on
disk. A stale copy under the floor is therefore left as it is; run without `--min-width` to refresh it.
`16384` — `VIEWER_MAX_PANO_WIDTH`, and GSV's widest frame today — is the value it exists for: the
[width tripwire](#the-width-tripwire)'s remedy, which should touch only what the viewer fleet cannot render.
A value at or below `--max-width` is refused, since it would filter nothing and quietly be the full sweep.
Every panorama the run examines lands in exactly one of written, under the cap, already had a copy, failed and
under `--min-width`; `unreached` is the part the runtime budget never examined. The summary line always ends
`…, N unreached, N under --min-width.`, as `0` when the option is not given.

**Budget the disk first, per city.** A display copy is not a thumbnail: measured on the committed
`samples/sample_pano.jpg` (13312 × 6656, 6.08 MB), the 8192-wide copy is **3.82 MB — 63% of the native file**
at the `DOWNSCALED_JPEG_QUALITY` of 85 (2.82 MB, 46%, at 75). Nearly every modern panorama is over the cap, so
sweeping the whole fleet is close to a **+63% commitment on the whole store**, taken all at once and never
given back — for a derivative the numbers above say is viewed about once per 4,850 copies cut. `--dry-run`
prints the count it would write, which is the number to multiply; check `df` on the store first.

#### What is still load-bearing

Three properties of the sidecar hold for as long as any copy is on a store:

* **The width is in the name.** The web app looks for exactly the name its own configured cap produces
  (`pano.downscaled.max-width`, 8192), and checks the header before serving it, so a change of cap is a new
  sidecar rather than an ambiguous overwrite — change `DOWNSCALED_MAX_WIDTH` in `downloaders/common.py` and
  the app's setting together, then re-run the sweep.
* **A sidecar is never a panorama.** Everything that lists `*.jpg` in a shard — `refetch_panos.py
  --from-store`, the sweep's own walk — excludes it by name (`is_downscaled_sidecar`). The cropper never
  sees one: crops are always cut from the native file, by exact path.
* **A failed sidecar never fails the panorama.** This governs the downloaders only while the switch is on,
  so today it describes a path nothing takes; it still governs `refetch_panos`, below. With the switch on,
  the native file is in place by the time the copy is written and is the [resume marker](#resume-ledgers);
  raising would re-attempt the pano every night, skip it at the exists() check, and never write the copy.
  That also makes the sweep **a repair pass, not a one-off**: `download_single_pano` returns `skipped` at its
  `exists()` check *before* the sidecar code, so a `display copy not written` line in `scrape.log` is only
  ever cleared by running `downscale_panos.py` again.

<a id="a-repaired-panoramas-copy-is-refreshed-never-created"></a>

##### A repaired panorama's copy is refreshed, never created

`refetch_panos.py` swaps the native bytes only under an unchanged frame — or, under `--recover-truncated`,
from 13312x6656 to 16384x8192, two frames whose copies are both 8192x4096 — so a sidecar left behind keeps the
width its name promises and reads as current to the sweep for ever: the viewer would go on serving a copy of
exactly the imagery the repair replaced. So `_refresh_display_copy` is the one thing the switch does **not**
fully turn off. It writes where a copy is already on the store and nowhere else — the switch says stop making
a new artifact nobody asked for, not start lying in the one that is already there. It never fails the swap
over it: the panorama is already on disk at that point, and re-fetching it would cost ~512 requests to redo
work that has landed. Crops are the artifact that is still *not* refreshed — see the `replaced` rows in
`refetch_log.csv`.

**If that rewrite fails, the copy is deleted (#122), and the next sweep repairs it — whenever one is run.**
Leaving it would be the one
outcome nothing could ever repair: the write is atomic, so a failed rewrite leaves the *old* copy intact, and
`sidecar_is_current` judges from dimensions alone (a decode per panorama is the whole cost the sweep exists
to avoid) while every swap `refetch_panos` makes leaves the copy's frame unchanged (`--recover-truncated`'s
13312x6656 to 16384x8192 included: both copy to 8192x4096) — so that old copy would
have *exactly* the expected dimensions, and every later sweep would report it `current` and write nothing. A
*missing* copy is what the sweep fills: the next `downscale_panos.py` run sees it absent and cuts a fresh one
from the repaired panorama, and until then the web app serves the native file, which is correct, just larger.
**Nothing schedules that sweep** — it runs only when a person [runs it](#running-the-sweep-by-hand) — so the
copy stays missing until someone does; that is a correct state, not one that repairs itself. The swap is
ledgered `replaced` either way, and `refetch.log` gets one `WARNING` line saying the copy was deleted.
Only that one file goes — the exact `.w<cap>.jpg` for the current cap, never the panorama, a copy at
another cap, or anything else in the shard — and only after a swap has landed, never on a refusal.

> **The one case that needs a person:** if the delete *also* fails, the stale copy is back to reading as
> `current` for ever. That is reported on stdout as well as in `refetch.log` (at `ERROR`), naming the file: delete it by
> hand, then run `downscale_panos.py`.

**Copies already on a store are left alone.** They cost disk and nothing else: every walker excludes them by
name, so a sidecar can never be mistaken for a panorama, and the web app serves whichever of the two it
finds. Removing them is an operator decision; the only copy any tool here deletes is the stale one above.

## The store is an archive, not a cache

A stored panorama is frequently **the only copy of that picture that will ever exist**, so replacing one is a
deletion rather than a refresh. Two measurements say so:

* **Roughly half the labelled panoramas are already retired at Google**
  ([47.9% survival](../reports/2026-08-09-photometa-census.md)). Nothing re-fetches those, ever.
* **Of the ones Google *does* still serve, about a quarter come back as a different picture** — same id, same
  frame, re-posed and re-graded pixels
  ([#114](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/114),
  [the re-render probe](../reports/2026-09-06-rerender-probe.md)). For those, the store holds the rendering
  the labels were actually placed on and Google no longer does.

The rule has two tiers, and they are not in tension:

1. **The download path never overwrites an existing panorama.** All three downloaders short-circuit on
   `os.path.isfile` before spending a single request — `gsv.py`, `mapillary.py`, `panoramax.py` alike. That
   check is also the resume marker, which is *why* it is easy to lose: a future writer that resumes some
   other way inherits none of this protection. It is a rule, not an implementation detail.
2. **A repair path may overwrite only on positive proof the replacement is strictly better.** That is what
   [`refetch_panos.py`'s gates](#what-it-will-and-will-not-do) are — `frame_grew`, `upscaled`, `undersized`,
   `too_black`, plus the `.part`-and-rename — with every other outcome leaving the stored bytes untouched.

A [kept larger original](#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records) (`<pano_id>.native`, #185 Part
2, switched off) is archive imagery under tier 1, and its two writes are stricter still: both go through
`atomic_output_path(..., overwrite=False)`, which refuses at the rename to replace a file that appeared during the
fetch. The `<pano_id>.jpg` beside one is a derivative of it, so `refetch_panos.py` never swaps it (`kept_original`).

**The gap this leaves, and what would close it.** A re-render that kept the frame size passes all four of
those gates: `dims_changed` catches only the ones whose dimensions moved, and nothing downstream can see the
rest, since `pano_x`/`pano_y` still index the file and it still looks right. The gate that would close it is a
**horizon-band MAE against the stored file**, refusing above a threshold. It costs **no extra requests** — the
fresh frame is already decoded at the point of the swap — and it separates the two populations by 45.6×
(≤ 0.0742 luma across 59 same-rendering panoramas, ≥ 3.3823 on all 19 re-rendered), so the threshold is not
delicate. Phase-correlation lock at zero shift is the stronger form.

**It is deliberately not built.** No writer runs today: the `fover` pass was decided against, so the gap is
latent rather than active, and a gate for a pass that does not run is speculative code that would rot.
Writing the requirement down is what stops the *next* repair path shipping without it. Adding it means adding
to `refetch_panos.py`'s `OUTCOMES`, deciding whether it belongs in `LEDGERED_OUTCOMES`, and extending the
byte-for-byte "the original survives" battery in `tests/test_refetch_panos.py`.

**The first built instance is `--recover-truncated`'s match gate**
([#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274),
[below](#recovering-truncated-files---recover-truncated)): the same horizon-band MAE, recompressed against
recompressed, before a swap that does change the frame. The gap above stays open for the `fover` path.

Noticing a re-render *without* a repair pass is a separate problem, because detecting one in pixels means
fetching the pixels. The cheap proxy is pose: photometa carries `heading`/`pitch`/`roll` at one metadata
request, 15 of the 19 moved (14 with a pose the fit can name), and
[`photometa_census.py --refetch`](../reports/2026-09-06-rerender-probe.md#how-we-would-ever-notice-this-again)
compares them across runs as `pose_drift`. It catches the re-poses, not the pure re-grades.

## A stored file that is not a whole JPEG

Every downloader skips a pano whose `.jpg` is already on disk, and that file is the resume marker: once it is
ledgered `1`, nothing looks at it again. The runner's own writes are atomic and checked before the rename, so a
broken file comes from somewhere else: a store assembled partly by another downloader, a copy that died
partway, a file whose ledger row was lost
([#239](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/239)).

**The image phases check before they ledger.** A file found on disk **with no ledger row** is judged by
`common.stored_jpeg_verdict`: a readable header and an end-of-image marker that closes the image (the store
pull's rule, up to 64 KB of trailer), and for a file that fails that, a second opinion, since that rule has
refused whole files before: a full decode of a file Pillow reads as a JPEG, **and** an end-of-image marker
anywhere after its first scan. The decode alone is not enough: libjpeg reads a zero-filled tail as scan data,
so a baseline file cut short and padded with zeros (what a preallocating copy that dies leaves) decodes
without an error. A file that passes either is ledgered `1` as before (a decode-only
pass writes an INFO line). A file that fails both is **not ledgered and not touched**, gets one ERROR line in
`scrape.log`, is counted in field 9, and the phase ends with

```
IMAGEDOWNLOAD: WARNING - 1 file(s) found on disk are not whole JPEGs (first: /srv/panos/city/ab/abc.jpg). They
were not ledgered and were left in place; run verify_store.py, or see docs/ops.md, 'A stored file that is not a
whole JPEG'.
```

and the `incomplete-on-disk` condition, which fails the night under the queue. It is neither a raise nor an
answer for `images-no-success`, and it neither counts toward nor resets any breaker. The runner never moves
or deletes a stored file on its own judgement, so the condition recurs every run until someone acts. Files
**already ledgered** are never reached; that is the sweep's job.

**What to do.** Run `verify_store.py` on the city (read-only unless asked; `--report CSV` lists the files,
`--ledger CSV` makes a long sweep resumable, `--max-runtime` bounds it):

```bash
.venv/bin/python verify_store.py /mnt/panostore/<city> --report /tmp/not-whole.csv          # look first
.venv/bin/python verify_store.py /mnt/panostore/<city> --quarantine /srv/quarantine/<city>  # then move them
```

`--quarantine DIR` takes the nightly queue's lock (run it outside the window, as the cron user, like the
readmit tools), re-judges each file, removes every bad pano's ledger row in one rewrite (with a `.bak-<stamp>`
and a `.quarantined-<stamp>.csv` beside the ledger), and then moves each file to `DIR/<id[:2]>/<id>.jpg`:
copied, compared byte for byte, and only then deleted from the store, with its `.w8192.jpg` display copy. The
depth artifact stays, and so does a [kept original](#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records)
(`<pano_id>.native`). A destination that already exists is never overwritten: that pano is listed and keeps
its row. The next scrape fetches each moved pano again. `DIR` must be outside the store. Exit codes: 0 nothing
found or all moved, 1 found (read-only), anything left, or files left unjudged by `--max-runtime`, 2 usage, 3
refused (a `--ledger` or `--report` naming a file it did not write included).

**A false refusal** (a file you have checked by eye and want kept): append its row by hand,
`<pano_id>,1,` to `pano_id_log.csv`, and the image phases never check it again (`verify_store.py` still
judges every file, ledgered or not). A file the check cannot read at all (a dead mount, a permission error) is
reported the same way as one that is not whole, so read the ERROR line's path before acting on it.

## Resume ledgers

Both phases resume from an append-only ledger, and both draw the same line: **a row means the outcome is
permanent.** Transient failures leave no row and retry automatically on the next run.

**`pano_id_log.csv` gates the image phase** (`pano_id,downloaded,fetched_at`):

* `1` — image on disk, or a prior success.
* `0` — the source has nothing for this pano. A permanent verdict, one per source:
  * **GSV** — no imagery at any zoom (a fully black tile at both, on a 200). Its breaker entry is 50, not 3
    (#166): a retired GSV pano is a permanent verdict and an ordinary one, at 7.9–8.4% of a large city's
    rows, so the bound is 49 false rows per city per night. A pano with no width/height in the pano list
    was a second verdict, reached at zero requests,
    until [#184](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/184); it now asks
    photometa for the frame, and is retried (no row) on a night photometa gives it no frame (unanswered, or
    "not found" while the probe sees imagery). Rows that verdict
    wrote are still in the ledgers: see [Re-admitting the dimensionless write-offs](#re-admitting-the-dimensionless-write-offs).
  * **Mapillary** — a 404, or a record that names the image and carries no original-resolution rendition.
    No Mapillary 404 has ever been observed — its "does not exist" is a 400, measured 2026-09-06 — so the
    record with no rendition is the one that fires in practice, and three of them in a row stop the run
    writing any more (see *[When the image phase stops trusting a source](#when-the-image-phase-stops-trusting-a-source)*,
    [#113](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/113)).
  * **Panoramax** — a 404 **carrying the catalog's own `Feature not found` body**, an item affirming a
    field of view other than 360 (a flat contributor photograph in the same bbox), or a well-formed, non-empty
    assets block that offers no `hd` rendition. Each rests on the catalog affirming something rather than on a
    status code or a missing key, *and* three in a row trip the same breaker: two of the three are
    wholesale failures wearing a per-pano face, so the affirmation and the breaker are both wanted here.

  A GSV probe answered with anything but 200, even with a black body
  ([#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166)), a Mapillary error envelope
  on a 200, a 404 whose envelope carries the auth signature (code 190 / `OAuthException`), a body that does
  not name the image, an image body that is not a JPEG, a Panoramax 404 *without* the catalog's body, a
  malformed or empty assets block, and an `hd` redirect the downloader
  [won't follow](downloader.md#imagery-sources) are none of them verdicts and leave no row.
* **no row** — never attempted, the last attempt failed transiently (a network blip, a failed tile, a full
  store), or [the breaker](#when-the-image-phase-stops-trusting-a-source) stopped trusting the source (both
  the withheld tripping verdict and every pano skipped after it). Retried next run.

**A damaged line costs its row, not the night** ([#203](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/203)): the reader decodes UTF-8 with bad bytes replaced,
strips NULs and reads a `"` as a literal character, so a torn row, an undecodable byte, a NUL or a stray quote
costs only that row, and that pano is attempted again. The fifth kind of damage, a field longer than
`csv.field_size_limit()`, makes the ledger unusable: the image phase sits the run out under
`image-ledger-unusable` until the line is removed by hand. See
[Repairing an image ledger the phase cannot read](#repairing-an-image-ledger-the-phase-cannot-read).

Deleting `0` rows, or the whole file, is the manual force-retry lever; existing `.jpg`s are simply
re-registered as skipped rather than re-downloaded — with a **blank** `fetched_at`, because the ledger has
no evidence of when they were fetched (next section).

A [store-mode pull](downloader.md#pulling-from-the-project-sidewalk-pano-store) (`--from-store`) writes only
`1` rows, each with a blank `fetched_at`. A pano the store does not hold tonight may be scraped tomorrow, so
its absence is never a verdict: it is counted in field 9 for that run, left unledgered, and retried next run.
It writes nothing to `depth_log.csv` either — a pulled `.depth.npz` is ledgered `saved` by the next scrape's
depth phase, which finds it on disk, at zero requests.

### Re-admitting the dimensionless write-offs

Before [#184](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/184), a GSV pano the pano list
gave no width/height for was ledgered `downloaded=0` without a request to Google. Those rows are never
retried. On the production store, `washington-dc/pano_id_log.csv` holds **1,349** of them (469 stamped
2026-09-24 and 880 stamped 2026-09-25; 1,348 labelled), and seattle-wa probably holds most of its 106
dimensionless records. The ledger has no reason column, so the repair is the force-retry lever above,
narrowed three ways, and it is an operator's decision, never the scraper's. `readmit_dimless_writeoffs.py`
removes a row only when it is a three-field `0` row, its `fetched_at` falls on a `--date` you name (no
default), **and** its pano is a GSV record without width/height in the pano list as served now:

```bash
mount | grep sshfs        # the store's mount must NOT carry workaround=rename (see below)
.venv/bin/python readmit_dimless_writeoffs.py /mnt/panostore/washington-dc --host sidewalk-dc.cs.washington.edu \
    --date 2026-09-24 --date 2026-09-25            # dry run: prints the count (expect 1349), writes nothing
.venv/bin/python readmit_dimless_writeoffs.py ... --apply   # outside the nightly window
```

Run it from the checkout's venv (`.venv/bin/python`, as the cron line does; the system `python3` has no
`requests`) and **as the cron user, never through `sudo`**: the queue's default lock is
`/tmp/sidewalk-scrape-queue.lock`, created mode 0664 by whoever opens it first, so a root-created lock (after
a reboot has cleared `/tmp`, say) would stop the next night's queue from opening it. `--apply` replaces the
ledger with a rename, which over sshfs is atomic only through OpenSSH's `posix-rename@openssh.com`; sshfs uses
it whenever the server offers it, and `-o workaround=rename` replaces it with unlink-then-rename, so check the
mount options first.

`--apply` takes the nightly queue's lock (exit 3 if a run holds it), re-reads the ledger under it, keeps the
whole ledger as `pano_id_log.csv.bak-<stamp>` and the removed rows as `pano_id_log.csv.readmitted-<stamp>.csv`,
and replaces the ledger; every other line is kept byte for byte. A second run finds nothing. A manual
`DownloadRunner.py` run outside the queue does not take that lock, so do not run one alongside. Only run it
once the #184 build is on the box: on the build deployed before it (c9ff03c) D8 stops DC, so the re-admitted
panos would wait unscraped, and a build from before D8 would write them off again the same night. It
never touches imagery, and a retry never overwrites any: every downloader short-circuits on an existing
`.jpg`, so a pano already on the store is re-registered as skipped. A re-admitted pano Google has retired
costs its photometa request and two probe tiles once more, and is written off again on that evidence.

### Re-admitting the photosphere write-offs

The same lever, for a different incident. Every `CAoS` row in every city's `pano_id_log.csv` on the production
store was a two-field `downloaded=0` when the
[2026-11-05 study](../reports/2026-11-05-photosphere-forms.md) read them: **1,752** rows in **25** cities, all
written before the `fetched_at` column reached the store on 2026-09-17, under whatever rule then governed a
failed `CAoS` fetch. **901** of them decode to the `AF1Qip` form of photo id, the form
[the photo host serves](downloader.md#a-gsv-user-photosphere-caos-id), in 19 cities (chicago-il 285, knox-oh
124, spgg 112, zurich 105). A ledgered pano is never attempted again, so #227 downloads none of them until these
rows go. `readmit_photosphere_writeoffs.py` removes a row only when it is a **two-field** `0` row whose id decodes to a
photosphere photo id of a `--form` you name (default `AF1Qip`): the shape every measured row has and the shape no
code since 2026-09-17 can write, so no date is needed, and no pano list either. A three-field `0` is a verdict
the current code wrote, and is never touched. The `CIHM` and `CIAB` rows stay: the host refuses those forms,
and a 400 for one of them is now exactly the `0` row they already are.

```bash
mount | grep sshfs        # the store's mount must NOT carry workaround=rename (above)
.venv/bin/python readmit_photosphere_writeoffs.py /mnt/panostore/chicago-il /mnt/panostore/knox-oh \
    /mnt/panostore/spgg /mnt/panostore/zurich ...        # dry run: one count per city, writes nothing
.venv/bin/python readmit_photosphere_writeoffs.py ... --apply   # outside the nightly window
```

Everything said of the dimensionless tool holds here: the checkout's venv, the cron user, the queue's lock
taken once for every directory given (exit 3 if a run holds it, or if any directory has no ledger), the ledger
re-read under it, the `.bak-<stamp>` and `.readmitted-<stamp>.csv` copies beside each ledger, every other line
kept byte for byte, a second run a no-op, imagery never touched. chicago-il's `CA/` shard already holds five
`AF1Qip` JPEGs left by #223's development measurement; each is re-registered as `skipped` on the next run. Run
it only once the build with the form-gated verdict is on the box: an earlier build fetches the re-admitted
`AF1Qip` ids all the same, but would raise on every re-admitted `CIHM`/`CIAB` id rather than ledger it, had any
been named. The first night after, a city with many re-admitted ids downloads them all in one image phase
(chicago-il: 285 photospheres of a few MB each). It prints one line per ledger as it is rewritten, so a failure
half way over sshfs says where it stopped. **The morning after the deploy**, the confirming measurement for the
verdict is the count of `refuses the CIHM form` / `refuses the CIAB form` INFO lines in chicago-il's `scrape.log`:
about 276 on the first complete pass, from the production address, and the same ids never again.

### `fetched_at`, and the two row widths

The third field is when the source answered: for a `1` row written by a download, the moment the file
landed; for a `0` row, the moment the source's "nothing here" was read. Local time with an explicit UTC
offset, the same `log_timestamp()` rendering as [`log.csv`'s column 1](#which-clock-each-field-is-on), so it
says which clock it is on. It exists because [the store is an archive](#the-store-is-an-archive-not-a-cache)
and file mtime was the only record of when a panorama was fetched — a record `refetch_panos`'s
`already_clean` gate already leans on, and one that any `cp` or `rsync` without `-t` destroys.

**A `1` row that registers a file already on disk carries a blank stamp.** That is the `skipped` verdict:
the downloader's `os.path.isfile` short-circuit, the source never contacted. The pixels were fetched by some
earlier run whose row is missing — killed between the atomic save and the append, the ledger deleted as the
force-retry lever above, a torn row the reader dropped, a store assembled by copy — and the only evidence of
*when* is the mtime. Stamping the moment of re-registration would relabel a 2019 fetch as today's, on a row
that is never rewritten, and the next copy without `-t` would then destroy the one date that contradicted
it. So the rule for a reader is **a non-empty stamp means we know when; a blank one, or a two-field row,
means the pixels predate the row and mtime is all there is** — the two spellings of "unknown" mean the
same thing.

**Two widths are legal and a long-lived store holds both.** Rows written by a build older than #129 are
`pano_id,downloaded`; rows after it are `pano_id,downloaded,fetched_at`. #129 was committed 2026-09-10 and
reached the production store on 2026-09-17, so on the store the boundary is the 2026-09-17 run, not the commit
date — a reader cutting a production ledger at 09-10 misfiles a week. Four specifics follow:

* **Old rows are never backfilled.** Two fields means it predates the change and mtime is the only evidence
  there will ever be. Inventing a timestamp from an mtime we already distrust would be worse than the blank.
* **A store created before the change keeps its two-column header** above three-field rows, so `head -1`
  under-reports. Deliberate: rewriting a production ledger in place is the O(n²) truncate-on-crash path
  [#55](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/55) removed, over the only record of
  what has been scraped. `progress_check` reads by position and skips the header by value, so a stale header
  costs nothing. A `csv.DictReader` on such a file *will* put the stamp under the `None` key — read it
  positionally.
* **The stamp is the last field on purpose**, so the id and the verdict stay in columns 1 and 2: `cut -d, -f1`,
  `cut -d, -f2` and `awk -F, '$2 == 0'` keep meaning what they meant. An end-anchored `grep ',0$'` does
  **not** — a timestamped row ends in the stamp, so that grep matches only two-field rows and would
  count the false `0` rows after a breaker trip as zero. Match the verdict by column, never by line end.
* **Parse the stamp defensively.** `progress_check` keeps any row whose id and verdict are intact and never
  reads the third field, so a crash can leave a row whose stamp is torn mid-write. A consumer of `fetched_at`
  treats an unparseable value exactly as a blank one — unknown — rather than raising.

**A repaired panorama's stamp dates the pixels the repair replaced.** `refetch_panos` writes nothing to this
ledger, and `refetch_log.csv` is `pano_id,status` with no timestamp, so after a `replaced` swap the current
pixels' fetch time is again recorded only in the mtime. No repair pass runs today, so this is latent; the
rule for a reader is that a `replaced` row in `refetch_log.csv` supersedes `fetched_at` for that pano. Giving
`refetch_log.csv` a stamp of its own is a separate decision — this change deliberately widened one ledger and
not a second.

**A rollback is the one thing to be careful about.** A build older than #129 reads rows with a hard
`len(row) != 2` and silently skips every three-field one — so every verdict recorded since the widening (on
the production store, since 2026-09-17) vanishes, and a fully-timestamped ledger parses as *empty*,
with nothing raised: permanent `0` verdicts stop being terminal and go back to Google nightly, duplicate rows
accumulate, and `log.csv`'s column 9 loses its prior-failure seed. Reader and writer ship in one commit, so
this cannot happen from a partial deploy; it can only happen by deliberately deploying an older build over a
store that has already been written. Roll forward rather than repairing.

**`depth_log.csv` gates the depth phase** with the same semantics — see
[Depth maps → The ledger](depth.md#the-ledger). The artifacts on disk are the ground truth; deleting the
ledger just makes the next run re-stat artifacts and re-request whatever is unresolved.

Panos filtered out for an unsupported `source` are deliberately not ledgered either, so adding support later
picks them up.

## Two things that keep a killed run honest

* **Images are written through a `.part` file and renamed into place.** An existing `.jpg` *is* the resume
  marker, so a download killed mid-write would otherwise leave a truncated file that every later run reports
  as a completed success. A stray `*.jpg.part` on the store is debris from a killed run and is safe to delete;
  the next run rewrites it.
* **Unattempted panos are shuffled each run.** Because a transient failure leaves no ledger row, it keeps its
  place in the server's ordering, so a stable iteration order would re-attempt the same failing head block
  every night and spend `--max-runtime` before reaching new work. Shuffling also stops a source-clustered
  `/adminapi/panos` response from starving whichever source sorts last. The depth phase shuffles for the same
  reason.

## Repairing `fover`-era panoramas

> **Decided 2026-09-05: the `fover` pass does not run.** The [pilot](../reports/2026-09-05-fover-refetch-pilot.md)
> re-fetched 200 Seattle panoramas against a copy of the store and found nothing to recover: the 512-px polar
> bodies CBK serves without `fover` are server-side upscales of the same data it served at 256 px with it, so
> the stored files already hold everything Google has for those rows. It also found that Google has re-rendered
> about a quarter of the panoramas it still serves, so a bulk re-fetch would have replaced those with a
> different picture, not a sharper one. The tool stays, as a tested, non-destructive repair pass for whatever
> next needs one; the section below describes it as built.

`refetch_panos.py` re-fetches panoramas that were downloaded while the CBK URL still carried `fover`, which
made Google serve the polar rows of a zoom-5 grid at half size — 320 of 512 tiles on a 16384×8192 frame. The
parameter is gone ([#68](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/68)), so new
downloads are clean, but the scraper never revisits an image it already has, so everything scraped before the
fix keeps its half-resolution polar caps until something re-fetches it deliberately. The measurement behind
all of this is [the CBK tile resolution report](../reports/2026-08-07-cbk-tile-resolution.md).

```bash
python3 refetch_panos.py <storage-dir> --worklist reports/data/<date>-fover-refetch-worklist-<city>.csv.gz \
    --max-runtime 240 --min-pano-interval 2 --dry-run
```

Run it **on the scraper box, against the same store the nightly cron writes to.** The two never conflict: the
nightly run skips any pano that already has a `.jpg`, and this one only ever replaces a `.jpg` that is
already there.

### What it will and will not do

It **repairs; it never backfills.** A pano with no image on disk is skipped — `DownloadRunner.py` owns
downloading, along with the ledger semantics that go with it. It writes nothing to `pano_id_log.csv`,
`depth_log.csv`, `log.csv`, or any depth artifact. Depth stays valid because artifacts index by fraction of
the frame, and the frame does not change — except under
[`--recover-truncated`](#recovering-truncated-files---recover-truncated), whose swap does change it, and where
depth stays valid for a different reason: the artifact holds nothing derived from the JPEG, and
`depth_backed_distance` indexes it by fraction of whatever image is passed at crop time.

**It replaces a stored panorama only when the replacement is strictly better** — this tool is the second tier
of [the archive rule](#the-store-is-an-archive-not-a-cache), which is where the reasoning lives and which also
records the one case these gates do not cover. Every outcome but `replaced` (and `--recover-truncated`'s
`recovered`) leaves the stored bytes untouched,
and the swap itself goes through the same `.part`-and-rename as a download.

The subtlest of the refusals is `frame_grew`, and it is the reason the tool probes before it fetches. Until
2022-03-22 the scraper's frame for a non-Seattle pano was, apart from two weeks in 2021-03 when it read a
hand-exported app CSV, never the app's: from 2021-03-19 it was a hardcoded 13312×6656 default, and before that
the size in Google's XML metadata, or the same default when that read failed
([the post-mortem](../reports/2026-12-21-truncated-panos-postmortem.md)). Only from 2022-03-22 did it size its
grid from the app's `width`/`height`. So a grid sized from a stored 13312×6656 file
can be too small for the pano Google holds. Google does not re-serve a pano larger
([#217](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/217)): scrape-time dimensions matched the
app's later record on 300 of 300 Seattle panos (SidewalkWebpage #4587's store calibration), live dimensions
drifted 0.0% twice ([census](../reports/2026-08-09-photometa-census.md),
[decay](../reports/2026-09-06-photometa-decay.md)), and no pano carries two frames
([crop-geometry review](../reports/2026-08-10-crop-geometry-review.md)). So the 61 of 62 stored 13312×6656
files under an app record of 16384×8192 in [the store-coverage study](../reports/2026-08-10-store-coverage.md)
are most likely default-frame stitches of 16384×8192 panos. Fetching the stored file's grid for such a pano
does not return a smaller version of it — it returns the **top-left 81% of it**, at exactly the stored file's
dimensions, with no undersized tile and no black anywhere. Nothing downstream could ever see it. Two
requests, spent before the 512-tile fan-out, rule it out. A probe answered with anything but 200 raises, so the pano counts as a transient failure rather
than as a frame that covers; before [#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166),
a 403 or 404 with a black body passed it.

The same check catches the opposite mismatch with a third request: a stored frame **larger** than Google now
serves (16384×8192 on a pano served at 13312×6656) has a black tile in its grid's own last column. That pano
ends as **`frame_shrank`**: not ledgered, stored bytes untouched, asked again on the next pass, as the
nightly downloader refuses the same frame. It is an answer, not a failure, so it neither counts towards the
five-in-a-row breaker nor sets the exit code — a work-list made of these would otherwise stop every pass
after five. Before
[#181](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/181), it passed the check, spent the full fan-out, and was
refused and ledgered as `too_black`. `too_black` remains the backstop for any other mostly black stitch.

| Outcome | Meaning | Requests |
|---|---|---|
| `absent` | no `.jpg` on disk — nothing to repair | 0 |
| `unreadable` | the stored file is not a readable JPEG; left for a human | 0 |
| `not_affected` | the stored frame implies a max zoom below 5, and the band is a zoom-5-only effect | 0 |
| `already_clean` | the file was written on or after `--fixed-after`, so it never carried `fover` | 0 |
| `dims_changed` | the work-list's frame disagrees with the stored one — see below | 0 |
| `kept_original` | a [kept larger original](#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records) sits beside the stored file, which is a copy resampled from it; swapping the copy alone would leave the two disagreeing (#185) | 0 |
| `gone` | Google no longer serves this pano at any zoom | ≤2 |
| `frame_grew` | Google serves this pano **larger** than the stored frame, so this frame would fetch a crop of it | ≤4 |
| `frame_shrank` | Google serves this pano **smaller** than the stored frame. Not swapped, **not ledgered**, not a failure ([#181](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/181)) | 5 |
| `upscaled` | only a fallback zoom was available; swapping would be a 4× **downgrade** | zoom-3 grid (≤32) |
| `undersized` | a tile still came back below 512 px: the CBK request is costing resolution again. Not swapped, **not ledgered**, and three in a row stop the run with exit 1 | full |
| `too_black` | the fresh stitch has more black than a real panorama does | full |
| `replaced` | swapped in | full |

The outcomes that cost requests — every one except `undersized` and `frame_shrank` — are remembered in
`<storage-dir>/refetch_log.csv`, with the same rule the two nightly ledgers use: **a row means the outcome is
permanent.** Anything transient — a failed tile, a mostly-black stitch, a full store — is counted, logged, and
left unledgered, so it retries on the next run.

The six zero-request outcomes (seven under `--recover-truncated`, with `not_truncated`) are **not** ledgered, on
purpose. Each is recomputed from the store in
microseconds, so a row would buy nothing — and two of them are properties of the flags rather than of the
pano: `already_clean` moves with `--fixed-after`, `dims_changed` with `--allow-dims-change` and whichever
work-list was passed. Ledgering them would lock one run's flag values in. Not ledgering them is also what makes
a re-run after a finished sweep cost nothing even if the ledger is deleted: a repaired file's mtime is newer
than `--fixed-after`, so it comes back `already_clean`.

`undersized` and `frame_shrank` are the other two exceptions, in the other direction. `frame_shrank` is not
ledgered because the answer can change: it is a fact about the stored file, whose frame is larger than the
pano's (a pano's frame does not change, [#217](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/217)), so a
swap or a hand repair of that file changes it, and a re-check costs five requests a pass. `undersized`'s
reason is different. With `fover` gone no tile should ever come back
below 512 px, so one that does means the request is costing resolution again — a property of the URL, not of
the pano. A permanent row per pano would burn the whole work-list against a bug in the request and exit 0
while doing it. Instead the run stops after three consecutive undersized fetches, exits 1 if it saw any, and
ledgers none of them; fix the request (`tests/test_gsv_tile_contract.py` pins the parameters) before
re-running.

**`--fixed-after` is the one flag you must set deliberately.** It defaults to `2026-08-07`, the date the fix
was merged, which is the earliest defensible answer. The right value is the date the scraper box actually
picked the fix up — **`2026-09-01` for the current production box**, which ran a checkout 183 commits behind
until the cutover ([history](history.md)), so everything it scraped between those two dates is `fover`-era
and the default would skip it. Setting it late costs a wasted re-fetch, setting it early skips files that do need repair —
but because `already_clean` is not ledgered, correcting it later and re-running picks those files up. The
gate reads the file's mtime, and nothing else can tell a clean file from a `fover`-era one (finding 6 of the
report), so mtime is load-bearing: a copy or restore that did not preserve mtimes makes every pano
`already_clean`, which is the safe direction but means the pass silently does nothing. A dry run's
`already_clean` count is the tell.

**`--allow-dims-change` is off, and re-framing is a separate decision.** By default the fetch uses the
*stored* file's frame, not the work-list's. Where the two disagree — [4.6% of a sampled
store](../reports/2026-08-10-store-coverage.md), nearly all of it the store holding an older, smaller frame —
the pano stops at `dims_changed` rather than being silently re-framed, because changing a pano's dimensions
moves every label's pixel coordinates relative to the image.

**`--allow-dims-change` is not the route for a truncated 13312×6656 file of a 16384×8192 pano.** It would fetch
at 16384×8192 and swap with no check that the stored corner is the same picture. Since
[#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274) that pair stays `dims_changed`
under the flag, with a line pointing at
[`--recover-truncated`](#recovering-truncated-files---recover-truncated), and the two flags together are an
error.

**Replacing a pano does not refresh crops already cut from it.** [Existing crops are the cropper's resume
marker and are not re-cut without `--force`](cropper.md#outcomes-exit-code-and-re-runs), so after a pass every crop cut from a `replaced` pano's
polar band is still the half-resolution one, and nothing on disk says so. The ledger is the list: delete the
crops of every pano with a `replaced` row (`grep ,replaced refetch_log.csv`) and re-run the cropper to pick the
repair up. The crops are the point of the pass, so plan that step with it.

### Getting a work-list

Affected *labels* are identifiable by geometry even though affected *panoramas* are not identifiable by image
analysis, which is what makes this tractable. `reports/scripts/pano_y_histogram.py --write-worklist` bins
every label's `pano_y` against the measured bands and writes the panos with a label in one:

```bash
python3 reports/scripts/pano_y_histogram.py sidewalk-seattle.cs.washington.edu --write-worklist
```

`--write-worklist` leaves the dated histogram artifact and its figure alone (it implies `--no-analysis`): the
histogram is a measurement dated 2026-08-07 and quoted by date in the report, while a work-list is regenerated
whenever a city's labelling has moved on.

That is ~7.5% of Seattle's labelled panoramas and ~4.5% of Columbus's. `--from-store` is the escape hatch for
a wider pass — every stored pano, which for the full store is several orders of magnitude more traffic, so
size it before starting.

### Sizing a pass

`--dry-run` answers this exactly, and costs nothing but a header read per pano. Seattle's work-list against
the production store on 2026-08-19:

| | |
|---|---|
| considered | 7,914 |
| `absent` — in the label DB, no image on the store | 16 |
| `dims_changed` | 72 (0.9%) |
| would fetch | **7,826** |

Nothing came back `not_affected` or `already_clean`, which is the expected shape: every pano a label-derived
work-list names is a zoom-5 frame, and none of them had been re-fetched yet. At 512 tiles and ~10 MB each
that pass is ~78 GB and ~4.0M tile requests — and about half of it will return `gone`.

One 16384×8192 pano is 512 tile requests and ~10 MB, so bandwidth is roughly the size of the slice being
repaired, and about half of it buys nothing because the pano is gone. `--min-pano-interval` is the throttle
that matters (it paces whole panos, not tiles), `--max-runtime` and `--max-panos` bound a session, and the
run stops itself after five consecutive transient failures — or three consecutive undersized fetches — rather
than spending the rest of the budget on a wall. Candidates are shuffled before the run, so a session that hits
its budget did a random slice of the work-list, not its head. `--measure` records what each re-fetch actually
recovered to `refetch_measurements.jsonl`, one line per swap as it lands; it decodes the stored frame as well
as the fresh one, so it roughly doubles peak memory and is meant for a pilot.

### Recovering truncated files (`--recover-truncated`)

Some stored files are **13312×6656 while the pano's recorded frame is 16384×8192**, and Google serves it at
that size ([#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274)). Each is the top-left
26×13 tiles of the 32×16 zoom-5 grid — 81% of each axis, 66% of the pano's area — and its seam does not
close. In 2020-21 the downloader sized a non-Seattle pano's grid at 13312×6656: its own hardcoded default from
2021-03-19, and before that Google's XML metadata or the same default as its fallback (which one, for a given
file, cannot be told now). That grid fetched the corner
([the post-mortem](../reports/2026-12-21-truncated-panos-postmortem.md)).
A pano's frame does not change ([#217](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/217)),
so the record is right and the file is wrong. The default mode cannot repair these: it fetches at the stored
frame and ledgers `frame_grew` for good.

```bash
python3 refetch_panos.py <storage-dir> --worklist <census.csv> --worklist-city <city> --recover-truncated --dry-run
```

**What it fetches.** Only the exact pair in `TRUNCATED_FRAMES` — stored file 13312×6656, work-list frame
16384×8192 — at the recorded frame. Every other row is `not_truncated`, at zero requests, and so is a row with
no frame in the work-list. A pair whose stored file is cut short is `unreadable`, also at zero requests.
`--fixed-after` does not apply. A ledgered `frame_grew` does not block a pano in this mode; every other
ledgered status does, and a second `frame_grew` is not written twice. So a pano that answers `frame_grew`
even at 16384×8192 (served larger still) has no terminal state in this mode: each pass spends its two or three
probe requests on it again, takes a `--max-panos` slot, and counts in the dry run's `would_fetch`. Accepted in
the plan, since no pano is known to be served wider than 16384. The stored file is decoded once before any
request, so one whose header and end marker are whole but whose body will not decode is `unreadable` at zero
requests, not a failure after the fan-out. That `unreadable` still goes through the fetch's bookkeeping: it takes
a `--max-panos` slot and the `--min-pano-interval` wait, counts in the dry run's `would_fetch` (the dry run does
not decode), and resets the consecutive-failure count. An OS error reading the file (`EIO`, a permission, the
file gone) is not `unreadable` but a transient failure, retried next run. The decode costs every candidate a
full-file decode (a fraction of a second at 13312×6656) before its first request, `gone` panos included, so a
`--min-pano-interval` paces requests a little more loosely than its value says. The file's size and mtime are
taken with the decode and checked again before the gate judges and before the swap; a file that changed during
the fetch is a transient failure, neither judged nor replaced.

**The gate.** After `gone`, `frame_shrank`, `frame_grew`, `upscaled`, `undersized` and `too_black`, and before
any write, the fresh stitch's top-left 13312×6656 is compared with the stored file on luma over rows
2560–5632 (tile rows 5–10, the band of the *recorded* height). The fresh band is re-encoded with the same
save the swap uses and decoded luma-only, so the comparison is saved file against saved file — the form the
[re-render probe](../reports/2026-09-06-rerender-probe.md) measured at 45.6× separation; stored against the
raw stitch is about 1.9×. It swaps only if the band MAE is at most `MATCH_MAX_BAND_MAE` (0.5, the geometric
midpoint of the probe's two populations) **and** no 512-px tile's MAE is above `MATCH_MAX_TILE_MAE` (1.5,
**not backed by any committed measurement**; the pilot sets it).

| Outcome | Meaning | Requests | Ledgered |
|---|---|---|---|
| `not_truncated` | not the pair, or no recorded frame in the work-list | 0 | no |
| `recovered` | matched; swapped in at 16384×8192 | full | yes |
| `mismatch` | did not match; the stored file is kept, and the band and worst-tile MAE go to both channels | full | yes |

`mismatch` is a neutral word on purpose: the gate cannot tell a Google re-render from a stored file the 2022
code resized from a zoom-3 grid, a stored tile left black, or encoder drift. The numbers on the line, and the
`--measure` record (written for both outcomes; for `recovered` only once the swap lands), are what separate
them. Those records go to their own file, `refetch_truncated_measurements.jsonl`: their schema is not the
`fover` records', and `reports/scripts/refetch_pilot.py` reads `refetch_measurements.jsonl`. The raw-stitch MAE,
the per-tile share of pixels off by more than 8 and the MAE of rows 5632–6656 are computed only for that
record. `frame_shrank` panos (Google serves 13312) keep their file, and their log lines are the list for a
SidewalkWebpage record fix.

**What the gate does not see.** A local change under about 1.5 MAE over a tile — a 200×200 blur of 10 luma is
about that — and anything outside the band: rows 0–2560 and 5632–6656, 54% of the stored file, the near
ground included.

**Work-lists.** `pano_id` plus `width`/`height`, or the census's `recorded_w`/`recorded_h` (a file with both
pairs is refused). A file with a `city` column needs `--worklist-city`, matched exactly; one that matches no row
is refused, since the census's city strings are not known to equal the store's folder ids. `--from-store` has
no recorded frame and is an error with this flag, as is `--allow-dims-change`.

**Afterwards.** The display copy, if there is one, is rewritten from the new raster as after any swap, and
must be: `downscaled_size` gives 8192×4096 for both frames, so a stale copy would read as current for ever.
Crops already cut near the seam of a truncated file wrapped at x = 13311, so they stay wrong after `recovered`
until they are re-cut. **Peak memory is about 1.0 GB a pano** (953–1,032 MB measured at 13312×6656 →
16384×8192, up to 1,052 MB with `--measure`; a default-mode `replaced` at 16384×8192 is 709 MB in the same
harness): the fresh 16384×8192 raster is 403 MB, and the gate adds the stored file's luma (89 MB, uint8) and one
512-row strip at a time. A pano with a display copy peaks higher, at **about 1.2 GB** (1,182–1,242 MB,
1,254–1,261 MB with `--measure`; a default-mode `replaced` with one is 966 MB): the refresh downscales the new
raster after the swap. The first draft held float32 copies and peaked at about 2.1 GB
([#275](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/275) review).

**Rollout, each step on Jon's OK.** `--dry-run` on one city's list: it prints the candidates' stored-mtime
range and a count per month, to read against the date the frame checks reached the scraper box; a truncated
file written after that is a writer path the checks miss, and the run waits. Then a pilot of about 20 panos with
`--measure` on a copy of the store with its own ledger, and its report under `reports/`, which fixes
`MATCH_MAX_TILE_MAE`. Then the full run, city by city, with `--min-pano-interval` and `--max-runtime`.

## The `log.csv` columns

Each run appends **one row of 20 positional comma-separated fields, with no header**, parsed by the
[log analyzer](log-analyzer.md). Durations are whole minutes (rounded). Fields 2–6 describe the XML metadata
phase — a stub since Google killed that endpoint in 2022, kept at fixed values purely so the column positions
never shift. Field 19 was added by [#124](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/124) (for [#43](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/43)); every row written before that
deployed has 18 fields. Field 20 was added by [#182](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/182); every row written before it has 19 (or 18). The analyzer reads all three widths, with the fields a row lacks blank.

| # | field | notes |
|---|-------|-------|
| 1 | run start timestamp | ISO-8601 **with an explicit UTC offset**, e.g. `2026-09-05 20:30:04.277106+00:00`. Rows written before [#101](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/101) are `str(datetime.now())` — the same shape without the offset, and without the `.ffffff` on the rare run whose microsecond landed on exactly 0. Read a bare one as UTC: every scraper host has run UTC, which is why the omission was survivable for as long as it was |
| 2 | metadata successes | always `0` (stub) |
| 3 | metadata failures | always `0` (stub) |
| 4 | metadata skipped | count of image-eligible panos (stub) |
| 5 | metadata total processed | count of image-eligible panos (stub) |
| 6 | metadata phase duration | effectively `0` (stub) |
| 7 | image successes | |
| 8 | image fallback successes | downloaded, but at a fallback resolution — only a lower level was available (zoom 3, or since [#74](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/74) zoom 4) for a frame whose reported dimensions need a higher one, so the stitch was upscaled to reach them. Real imagery, materially less of it. **Not** simply "downloaded at zoom 3": an old pano whose own max zoom is 3 is at its native resolution and counts in field 7. Was a constant `0` before [#52](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/52) because nothing ever returned the verdict, so runs before that show every fallback inside field 7 |
| 9 | image failures | includes prior runs' permanent failures, seeded from `pano_id_log.csv`; a transient failure is not ledgered, so it is counted again if it fails again next run. So is a file found on disk that is not a whole JPEG ([#239](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/239)) |
| 10 | image skipped | includes panos already downloaded on previous runs, seeded likewise |
| 11 | image total processed | sum of fields 7–10 |
| 12 | image phase duration | |
| 13 | depth successes | |
| 14 | depth failures | includes permanent `unavailable` outcomes — **not an alert signal**, see below |
| 15 | depth skipped | panos already resolved in `depth_log.csv` |
| 16 | depth total processed | sum of fields 13–15 |
| 17 | depth phase duration | |
| 18 | total run duration | |
| 19 | depth corpus size | the number of GSV panos the depth phase was given — the denominator for the backfill's progress, which nothing else in the row carries (field 16 says how many are resolved, not out of how many). Known before either phase runs, so it is present on a crashed run too; blank only on a row written before it was counted (the timestamp-only rows: a run that died in the pano-list fetch or between it and the phases, a `pano-schema-drift` stop, which fetched the list but ran neither phase, and a stop just before the count — see [Blank fields mark a crashed or stopped run](#blank-fields-mark-a-crashed-or-stopped-run)) and on every row older than the field. Written whether or not depth ran, so a `--skip-depth` or stood-down run reads `0,0,0,0,0,K` — five zeros and the work still waiting. A `0` here is not a corpus: it is what an empty or source-less pano-list answer writes, and the analyzer refuses it in favour of an earlier row rather than reporting the city as having no GSV panos |
| 20 | image attempts raised this run | unledgered, so retried next run — mostly transient, though some raise on every run (a [retired Mapillary image](#when-the-image-phase-stops-trusting-a-source)), which is why the analyzer's rule waited for a 25-night fleet read before reading it. The per-run number field 9 cannot give (field 9 is prior + tonight, permanent + transient). A GSV push-back counts; a frame disagreement does not (it is Google answering), nor does a [retired pano beside a kept original](#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records) (switched off), nor a skip — the same count `images-no-success` reads. Store mode writes its unpulled count (absent, truncated, unplaced, unsafe id), since it ledgers no permanent verdict. Blank when the image phase did not finish, and on every row older than the field ([#182](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/182)). The [log analyzer](log-analyzer.md#a-steady-set-of-raisers-and-what-field-20-was-needed-for) reads it: a steady set of at least 3 on each of 7 nights (the most of a night's passes) is a WARNING |

`LOG_CSV_FIELD_COUNT` in `DownloadRunner.py` and `LOG_COLUMNS` in `log_analyzer/analyze.py` must move
together; a test asserts they do.

### Which clock each field is on

Field 1 is the **wall clock, stamped with its offset** — the one thing a wall clock is good for, namely
*when* the run happened. Every duration (fields 6, 12, 17, 18) is measured on `time.monotonic()` instead, so
neither an NTP step nor a DST transition can invent or delete an hour of runtime. That distinction stopped
being academic when the schedule moved into a named timezone: the Pacific night window the
[queue](downloader.md#nightly-deployment) runs in contains 02:00 local, so a wall-clock duration would be an
hour out twice a year — and the log analyzer warns at 3× the median runtime, so the whole fleet would have
reported an abnormally long run on the same night, with nothing actually wrong.

### Blank fields mark a crashed or stopped run

A run that crashes — or is stopped — still appends a full 20-field row: every phase that completed keeps its
real counts, and every phase field from the first unfinished phase onward is blank. Field 19, the corpus size,
is not a phase result: it is known before either phase runs, so it is filled on a crashed row too. Field 20 is the image phase's own report: filled when the image phase finished (a depth-phase crash keeps it), blank when it did not. Visibly
missing data, never a fabricated `0`. A row that is only a timestamp, field 19 included, means neither phase
ran, and `scrape.log` says which of four reasons it was:

- **the pano-list fetch against the webserver failed**, the likeliest: `Run crashed before the scrape started`
  with its traceback;
- **the list was fetched but its schema had moved**, and the run stopped before scraping it (the
  `pano-schema-drift` condition, [#161](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/161)):
  `Pano list schema drift`, and `WARNING: the pano list's schema has moved` on stdout, which cron mails;
- **a stop or crash after the fetch but before the phases**, for example while the store's ledgers are read to
  judge an empty list: `Run crashed before the scrape started` too, with a traceback that is not the fetch's
  (a stop's ends in `SystemExit: 143`);
- **a stop or crash in the instant before the corpus is counted**, at the top of the scrape: `Run failed`.

A stop or crash *after* the count, in the budget split below, leaves every phase field blank but field 19
filled, and also logs `Run failed`.

One kind of row is blank in the middle rather than from a point onward: an
[image ledger the phase cannot read](#repairing-an-image-ledger-the-phase-cannot-read) leaves fields 7–11 and
20 blank, while field 12 (the phase's near-zero duration), the depth fields and field 19 are filled, because the
image phase sat the run out and the depth phase still ran ([#203](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/203)).

Blanks are new as of [#49](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/49) — historical
rows are all-integer — so readers must treat them as missing data (`pandas.read_csv` surfaces them as `NaN`,
turning those columns `float64`) rather than feeding them to `int()`.

Fields are accumulated in memory and written once in a `finally`, which is why even a crash between phases
produces a single full-width row. `SIGTERM` is translated into `sys.exit(143)` so a stop runs those `finally`
blocks instead of discarding the evidence. The `try` behind that `finally` opens before anything slow, the
budget split included: with a `--min-depth-runtime` reservation the run reads the city's whole
`depth_log.csv` off the store before either phase starts, and a stop there used to exit 143 with no row at
all. It now leaves a row whose every phase field is blank, the XML stub's included, with field 19 filled,
since the corpus size is counted before the ledger is read; a stop in the instant before even that count
leaves field 19 blank too, never `0`. Between the pano-list fetch and the phases, the handler that writes
the fetch-failure row covers every statement, including the ledger read that judges an empty list, so a
stop there leaves the timestamp-only row.

### The depth failure count is not an alert signal

Field 14 includes `unavailable` — a permanent, expected, non-actionable outcome — so the first backfill runs
show large failure numbers that are entirely normal. The success/failure/unavailable split goes to stdout and
`scrape.log`; the row has no separate column for it.

Its size is not a signal; **a night on which it is the only outcome is.** The fleet saves about 60% of its
requests on a healthy night (63.8% over the week to 2026-09-27; per city anywhere from 35% to 100%), so several nights of requests with field 13 at `0` is an outage, and the
[log analyzer](log-analyzer.md#checks) reports it — see
[When the depth phase saves nothing](#when-the-depth-phase-saves-nothing).

### Reading the backfill from the row

**`depth_total` (field 16) is not the resolved count.** It is success + failed + skipped, and `depth_fail`
carries *transient* failures alongside permanent `unavailable` verdicts — and a transient failure is
deliberately not ledgered, so those panos are requested again next run. Reading progress from field 16 lets a
city report `depth complete` while panos have no artifact and never will (the ordinary end-state of a
backfill: the last stragglers are exactly the ones that keep failing), and makes the figure run **backwards**
when a heavy-failure night is followed by a quiet one.

What is resolved is what the ledger holds: **`15 + 13`** (skipped, i.e. everything the ledger already
accounted for at the start of the run, plus this run's saves). That undercounts by this run's `unavailable`
verdicts — permanent and ledgered, but indistinguishable from transient ones inside field 14 — which arrive
in the count one night later, when the next run reads them back as skips. It is a lower bound that converges,
and it can only ever delay "complete", never assert it falsely.

So the work left is `19 − (15 + 13)`, the request rate is the per-night sum of `13 + 14`, and the ETA is the
work left over the rate at which **panos** (not requests) are being resolved — which is what the
[log analyzer](log-analyzer.md#the-depth-backfill) prints per city and for the fleet.

Two shapes to read carefully:

- A row whose five depth fields are all `0` is a phase that **accounted for nothing** — `--skip-depth`, a
  block latch, `streetlevel` missing, a run that crashed before the phase, or a city whose ledger is still
  empty and whose image phase spent the whole budget. It is not a city with nothing resolved, so the analyzer
  takes "resolved" from the newest row on which the phase ran.
- An **unwritable ledger does not write five zeros.** `download_depth_maps` returns
  `(0, 0, skipped, skipped)` when it cannot open `depth_log.csv`, so the row looks like a phase that reached
  the ledger and made no requests. The row cannot distinguish that from running out of budget, which is why
  the analyzer names both candidates instead of asserting one.

## A GSV pano refused for a frame disagreement

Since [#74](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/74) the image phase refuses a GSV
pano whose app-reported `width`/`height` is not a frame Google serves, rather than stitching the top-left
corner of a larger one. Each refusal is one stdout `WARNING` and one `scrape.log` `ERROR`, both containing
`frame disagreement`; it is counted in `log.csv` field 9, never ledgered, and retried every run. Field 9 is
seeded with older failures, so the count is not readable there. Since
[#185](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/185) the run counts them itself: a
nonzero count prints one end-of-phase line on stdout and in `scrape.log` (at WARNING, and worded without the
words `frame disagreement`, so the grep below still counts exactly the refused panos),

```
IMAGEDOWNLOAD: WARNING - 2 pano(s) refused (frame-disagreement condition); not ledgered, retried next run. See docs/ops.md#a-gsv-pano-refused-for-a-frame-disagreement
```

writes `frame_refusals` into the run summary, and raises the `frame-disagreement`
[condition](downloader.md#a-city-can-finish-ok-and-still-fail-the-night), so **one refusal fails the night**
and reaches the alarm ([Hearing about a bad night](#hearing-about-a-bad-night)). The condition's detail names
the first refused pano; `grep "frame disagreement" <store>/<city>/scrape.log` still lists the rest. A refusal
is Google answering, so it never feeds the `images-no-success` condition, however many there are. The remedy
is on the app side: a SidewalkWebpage `gsv_data` refresh that corrects the stored dimensions to what Google
serves. A pano's frame does not change, so a disagreement means the app's record is wrong
([#217](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/217)). Keeping such a pano at
Google's larger frame instead is #185 Part 2, built behind a switch that ships **off**:
[the next section](#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records).

## A GSV pano kept at a larger frame than the app records

**Switched off.** `gsv.KEEP_SERVED_LARGER_ORIGINALS = False` ships off, and with it off nothing in this section
happens: such a pano is [refused](#a-gsv-pano-refused-for-a-frame-disagreement) exactly as before, with no extra
request, stat or write. It is off because the rate has stayed at zero
([the 2026-10-06 report](../reports/2026-10-06-fleet-thresholds-and-frame-refusals.md) and every count since),
and because a new kind of file on the archive is the owner's call. Like `common.WRITE_DISPLAY_COPIES` it is not a
flag: turning it on is a one-line pull request, and a test pins the shipped value
([#185](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/185) Part 2).

**What it catches, with the switch on.** Photometa's own frame refusal for a pano whose app `width`/`height` is
not a level Google serves, when Google's top level is **strictly larger on both axes at the same aspect ratio**,
no larger than 16384×8192 (`MAX_PANO_PIXELS`), and fetchable natively (the stitcher's zoom for that frame is the
top level, never assumed). A pano's frame does not change
([#217](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/217)), so this is a pano whose app record
is wrong and too small: the 13312×6656 its rows held until SidewalkWebpage evolution 135 (2022-03), or a value
inferred by evolution 366 part 1. Every other refusal stays a refusal: a non-512 tile size, a pano with no app
dims (#184), the tile-probe arm, a frame not larger on both axes, another aspect, a frame over the ceiling, a
pyramid whose top is not fetchable natively.

**What it writes.** One fan-out at Google's frame, saved as **`<pano_id[:2]>/<pano_id>.native`**: an ordinary
JPEG under a name that does not end in `.jpg`, so `walk_store_panos` and any lister keyed on the extension never
take it for a panorama. It is read back from disk and its size checked, then **`<pano_id>.jpg`** is written as a
uniform LANCZOS resample of it at the app's frame. The copy is therefore a **second JPEG generation** of the
original, deliberately: the night's copy and a rebuilt one come from one code path and are the same bytes.
**Neither write ever replaces a file** (`atomic_output_path(..., overwrite=False)` re-checks the target at the
rename; an original or copy that appeared during the fan-out aborts the pano, transiently). The pano is ledgered
`1` with tonight's stamp, as any success. The [width tripwire](#the-width-tripwire) is not run on Google's width:
the viewer opens `<pano_id>.jpg` at the app's width, which is checked as for every pano, and never the original.

**The labels: an assumption, not a measurement.** The app projects a label against its recorded frame, and stored
`pano_x`/`pano_y` reproduce from the stored POV against the recorded dims for 95-100% of labels
([era-replay study](../reports/2026-08-09-era-replay-study.md)). So a uniform resample of the whole pano to the
recorded frame keeps a label on its referent **if** the label was computed against that recorded frame. That is
unmeasured for this population, and no crop preflight can see the other case.

**What you hear.** One `WARNING` per pano on both channels naming `<pano_id>.native`, an end-of-phase line

```
IMAGEDOWNLOAD: WARNING - 1 GSV pano(s) kept at Google's larger frame beside an app-frame copy (served-larger-kept condition); the app's record is wrong. See docs/ops.md#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records
```

`served_larger_kept` in the run summary, and the `served-larger-kept`
[condition](downloader.md#a-city-can-finish-ok-and-still-fail-the-night), so the night fails once per pano. None
of these lines contains `frame disagreement`, so the refusal grep still counts only refusals. `scrape.log` also
gets one line as the original lands (`kept the WxH original as ...`), the durable record if the run dies before
the copy does.

**What to do.** Fix the app's record (a SidewalkWebpage `gsv_data` refresh, as for a refusal). Once the record is
corrected the copy fails the cropper's dims preflight (`dims_mismatch`), and the `.native` is the file to
regenerate the copy from; nothing does that automatically.

**A run that dies mid-pano.**

| Stopped at | On disk | Next run, switch on | Next run, switch off |
|---|---|---|---|
| during the fan-out, or writing the original | nothing (a `.native.part` after a SIGKILL, which nothing reads) | the whole pano again | refused, as before |
| after the original, before the copy | `<pano_id>.native`, no `.jpg`, no row | the copy is rebuilt from the original at **zero requests**: a skip, ledgered `1` with a blank stamp, checked as a found file (#239); the condition fires | refused while Google serves it; **once Google retires it, a permanent `0` is ledgered beside the original** (the orphan, below) |
| after the copy, before the ledger row | both files, no row | a skip at the on-disk check, checked, ledgered `1` with a blank stamp; not counted again as kept | the same |

An original that cannot be used (unreadable, not whole, not larger than the app's frame at its aspect) is left
untouched with one `WARNING` on both channels, and the pano is refused as a frame disagreement naming the file.
With the switch on, a pano Google no longer serves at all is never ledgered `0` while an original sits beside
it: it raises `KeptOriginalRetiredError` naming the file, unledgered, and **every run fails the night** through
the same `served-larger-kept` condition until someone repairs the orphan (below). The pano's own `WARNING`s
name the full path; the end-of-phase line is

```
IMAGEDOWNLOAD: WARNING - 1 retired GSV pano(s) beside a kept original no copy can be made from (served-larger-kept condition); not ledgered, retried next run. See docs/ops.md#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records
```

and the condition's detail reads `1 retired pano(s) beside a kept original no copy can be made from; first:
<pano_id>.native` (after the kept panos' half when there are both). Google answered, so it counts as an answer,
like a frame disagreement: not in `log.csv` field 20, and never `images-no-success`. Nothing re-checks a `.native`
after it is written, and the whole-file check recovery runs (the same as for any found file, #239) cannot see
damaged scan data under an intact header and end marker.

**The other tools.** `downscale_panos.py`, `scan_black_bands.py` and `verify_store.py` judge `<pano_id>.jpg`
only, never the original. `verify_store.py --quarantine` moves the `.jpg` and its display copy and **leaves the
`.native`** (as it leaves the depth artifact); with the switch on, the next scrape rebuilds the copy from it.
**With the switch off, a quarantine makes an orphan**: the row and the copy are gone, so the next scrape refuses
the pano nightly while Google serves it, and ledgers it `0` once Google retires it.
`refetch_panos.py` refuses a pano with an original at zero requests (`kept_original`), `--recover-truncated`
included: a 13312×6656 copy whose record was later corrected to 16384×8192 has a truncated file's two frames, but it
is the whole pano resampled, not a corner of it, so do not read such a pair as truncated when a `.native` is beside it. `--from-store` pulls
`<pano_id>.jpg` by name, so a collaborator gets the copy only. The cropper reads `<pano_id>.jpg`.

**The orphan, and its repair.** An original with no copy. First look the id up in the city's ledger
(`grep '^<pano_id>,' pano_id_log.csv`): a run reaches only a pano with **no row**. A `0` row is what a switch-off
period leaves once Google retires the pano (the table above), and while it stands no run looks at the pano again,
switch or no switch. Delete that row outside the nightly window, as for any false `downloaded=0` row (a true one
costs only a re-attempt). Then two kinds, told apart by `jpeg_dimensions` of the `.native` against the app's
current frame:

* **Larger than the app's frame** (the common one: a run died between the two writes, or a quarantine took the
  copy, and the app's record is still the small one). With the switch on, the next run rebuilds the copy at zero
  requests; so if the switch is off, turn it on for one more run, let it rebuild, then turn it off.
* **Equal to the app's frame** (the record has since been corrected). Recovery will not use it; copy it by hand,
  outside the nightly window, to a temporary name and move it into place without replacing anything, so a run
  never meets a half-written `<pano_id>.jpg` and a file that appeared meanwhile is kept:

  ```bash
  cp <pano_id>.native <pano_id>.hand-copy && mv -n <pano_id>.hand-copy <pano_id>.jpg
  ls <pano_id>.hand-copy 2>/dev/null && echo 'not moved: a <pano_id>.jpg is already there; leave both and ask'
  ```

  The next run finds it with no row, checks it as a found file (#239) and ledgers it `1` with a blank stamp.
  Any other size: leave both files alone and ask.

**Before turning the switch off again.** The rebuild of a lost copy is gated by the switch too, so first list
every original and confirm each has its copy, and run the same check again after any `verify_store.py
--quarantine` while the switch is off:

```bash
find /mnt/panostore -name '*.native' | while read n; do [ -f "${n%.native}.jpg" ] || echo "no copy: $n"; done
```

## Edge black bands

Some panoramas hold exact black where imagery should be, as a band along the bottom or right edge of the
frame: [#156](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/156)'s D4 shape (a frame
reported larger than Google serves leaves the right and bottom 18.75% black, under the stitcher's 50%
whole-frame guard) and the fallback stitches from before
[#68](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/68). Every crop cut from such a pano
inherits the problem, and the cropper's window check cannot see all of it: it misses a bottom band thinner
than a sixth of the pano, and the D4 shape outside its bands
([Cropper → the content check](cropper.md#the-content-check-black_content)). So
[#179](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/179) added a pano-level check, one
primitive in `downloaders/common.py` used in two places.

**What counts as a band.** `edge_black_bands` measures how deep the exactly-black band (luma 0, the same
definition as `black_fraction`) runs in from the bottom edge and from the right edge, as a fraction of the
frame. It judges the frame at 1/8 scale. A stored JPEG is read in Pillow's draft mode, luma only, which takes
about 0.08 s on the repo's 13312×6656 sample and never builds the full raster. A stitch in memory is
box-reduced, about 0.12 s at 16384×8192. A line belongs to the band when at least
`EDGE_BAND_LINE_MIN_BLACK` (98%) of it is exact zero, counting inward from the edge until the first line that
is not. A black stripe with imagery between it and the edge is therefore not an edge band, and neither is a
night scene or a near-black nadir, because JPEG noise keeps them off 0. A band deeper than
`EDGE_BAND_MAX_FRACTION` (strict `>`) is **deep**.

**`EDGE_BAND_MAX_FRACTION` is 0.05, set from the tile grid and kept by the store calibration.** A camera's
genuinely black nadir cap is also a bottom band (a spherical cap maps to whole rows of the frame), so only depth
separates it from a fault. One zoom-5 tile row is 1/16 = 6.25% of the frame, so any band a grid leaves is over
the limit with room to spare, while a black cap up to 9° of elevation is under it. The
[calibration](../reports/2026-11-22-edge-band-calibration.md) swept 133,919 frozen panos (every non-GSV pano,
and a census or a 2,500-pano sample of each folder's GSV panos) and found:

- On GSV stitches, no exact-black band shallower than 0.0745 and no black cap: the 32 stitches with a band at all
  sit at tile-grid depths. Rule D1 could not confirm 0.05, because 18 of those bands are not the stitcher's
  tile-row shape as its rule defines it and all 18 are deeper than both candidates (0.05, 0.0605), so 0.05 stays
  and the value is the owner's to revisit. Every limit under 0.0745 flags the same 32 panos. The project owner
  looked at the 18 on 2026-11-24: all are missing imagery, the same failure in each, none a cap or a dark scene,
  so flagging them is correct. None of the 18 is served any more (a tile probe the same day), so whether the
  provider or the download left the black cannot be settled by re-fetching, and the stored files are the only
  copies.
- On Mapillary, exact-black camera caps at 0.174 (juneau-ak, 8000x4000) and 0.1875 (richmond-va, 11000x5500), all
  over the limit; richmond-va's 12288x6144 panos carry a near-black cap at about 0.138 with no exact band.
  Panoramax and the other Mapillary frames carry none, apart from one kaysville-ut pano at 0.1816.
- 2 of 869 stored photospheres are over the limit.

**Exact black depends on the encoder.** The stitcher's canvas is exact RGB 0, so the downloader's own
check reads it exactly. A *stored* JPEG is another matter: a region written as RGB 0 decodes to luma 1 at 26
of Pillow's 96 JPEG qualities, and with the DC quantiser Google's own tiles use, and every Mapillary and
Panoramax pano on the store is the provider's bytes. A sweep that measured only exact black over such files
would conclude "no caps" from a measurement that cannot see them. So the sweep records a second band beside
the exact one, of luma at or under `EDGE_BAND_NEAR_BLACK_LUMA` (2), from the same decode
(`edge_band_report_from_file`). A night scene is luma 1–8 with noise and a near-black nadir written as RGB 2
sits exactly on that ceiling, which is why the near band is a **recorded measurement** for the calibration,
not a verdict: the work-list is cut on the exact band, and the downloader's in-memory check is unchanged.

### The downloader saves and flags a stitch with a deep band

`gsv.download_single_pano` measures the stitch **after** the atomic save and never refuses it
([#213](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/213) review, decision S1). The store is an archive: a refused pano that Google later retires is
lost for good, while a saved one with a band costs a work-list row and one alarm, and even a D4 stitch holds
the real pano losslessly in its top-left. The calibration found no cap on a GSV stitch and its rule could not
confirm the limit, so 0.05 stays, and since
[#181](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/181) both arms refuse a frame
larger than served *before* the fan-out, so what reaches this check is the class nobody has measured — a
genuinely black nadir cap deeper than 9°, or Google serving black tiles inside the pano — which a refusal
could not clear and which the calibration needs to see.

What you see, on a night it happens:

- one `IMAGEDOWNLOAD: WARNING - pano <id>: saved with an exactly-black edge band N% deep along the bottom and
  M% along the right (limit 5.0%, #179) ...` per pano, on stdout and in `scrape.log`;
- one end-of-phase line, `IMAGEDOWNLOAD: WARNING - N GSV pano(s) saved with a deep exact-black edge band
  (edge-band condition) ...`, on both channels;
- the `edge-band` [condition](downloader.md#a-city-can-finish-ok-and-still-fail-the-night) in the run
  summary, whose detail names the first pano. The city stays `ok`; the night exits 1.

The pano is ledgered `downloaded=1`, so it is said **once, ever** — the file is the resume marker, and the
next night skips it at zero requests. It is **not** a frame disagreement: no exception is raised, the lines
never contain `frame disagreement`, and the frame-disagreement count ([#207](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/207)) does not move.

**The morning after:** run `python3 scan_black_bands.py <store>/<city>` (or read its ledger if it has run)
and look at the named pano. A band that is imagery Google really served — a deep black cap — means the limit
is too low for that source: raising `EDGE_BAND_MAX_FRACTION` is the owner's call (the
[calibration](../reports/2026-11-22-edge-band-calibration.md) could not justify one by depth), and the pano needs
nothing. A band that is not imagery is a pano to repair as the work-list describes. To count flagged panos
over time, `grep -c "saved with an exactly-black edge band" <store>/<city>/scrape.log` — the per-pano line;
the end-of-phase line is worded differently (`deep exact-black`) so it does not add one per night.

### Sweeping the store: `scan_black_bands.py`

```bash
python3 scan_black_bands.py <storage-dir>                     # ledger every pano, write the work-list
python3 scan_black_bands.py <storage-dir> --max-runtime 240   # a slice; the rest report as unreached
python3 scan_black_bands.py <storage-dir> --min-band 0        # list every pano with ANY band: calibration
```

**Keep its outputs off the store.** By default both files land *inside* `<storage-dir>`, and on a host whose
account can write the store that write succeeds. Pass `--ledger` and `--worklist` outside the store every time.
The #179 calibration went one step further and never handed the tool a store path at all: it swept a
**symlink farm** on local disk, `<farm>/<city>/<shard>/<id>.jpg`, real shard directories and each file a
symlink to the stored pano. `walk_store_panos` lists and `os.stat`/Pillow follow links, so the ledger's `size`
and `mtime_ns` are the stored file's and even a forgotten default lands on scratch:

```bash
python3 scan_black_bands.py <farm>/<city> --ledger <out>/<city>/black_bands.csv \
    --worklist <out>/<city>/black_band_worklist.csv --max-runtime 240
```

`reports/scripts/edge_band_calibration.py frame` builds such a farm from a frozen id list, and its `run`
dispatches the unmodified tool over it under a read-rate cap; see
[the calibration report](../reports/2026-11-22-edge-band-calibration.md).

**It reads, and writes only its own two files.** No panorama is written, moved or deleted. The files are:

- `<storage-dir>/black_bands.csv` (`--ledger`), one row per pano scanned: `pano_id, size, mtime_ns, width,
  height, bottom_band, right_band, near_bottom_band, near_right_band, seam_mae`, with the depths as fractions
  of the frame, whatever they are — the `bottom`/`right` pair is exact black, the `near_` pair is luma ≤
  `EDGE_BAND_NEAR_BLACK_LUMA` (above). `seam_mae` (`common.seam_mae`, from the same decode) is the mean luma
  difference between the pano's first and last columns at 1/8 scale: a whole 360° pano wraps, so it reads
  like two neighbouring columns, while a file cut short on the right does not (the #274 13312×6656 corners;
  [the post-mortem](../reports/2026-12-21-truncated-panos-postmortem.md)). It is recorded, never cut on: no
  threshold exists until a calibration sets one. A frame with no two sides at 1/8 (8 px wide or narrower) has
  no seam and is ledgered `nan`, with its bands: whoever reads the column (the seam calibration first) must
  skip `nan`. A ledger written before the column existed has nine fields
  and is kept aside as another version's, so the first sweep after the upgrade decodes every pano again (and
  rewrites the work-list from only what it reached; see the work-list below). The column's name is its
  definition: a change to `SEAM_COLUMNS` or the reduction must rename it, or old rows read as current under
  a different measure. Each row is on disk as soon as its verdict lands, so a killed run keeps its progress. A row that does not parse (a torn last row, a repeated header) is skipped, counted on
  stdout, and its pano scanned again (a last row torn without its newline is closed before the next run
  appends, so it costs one row, not two); a ledger whose header is another version's (it starts
  `pano_id,size,mtime_ns` but is not the current layout) is kept aside as `black_bands.csv.stale-N` and a
  fresh one started; an empty file is started in place. **A `--ledger` that is not a black-bands ledger at
  all — a city's `pano_id_log.csv` is one typo away — is refused: exit 3, nothing written, nothing moved.**
- `<storage-dir>/black_band_worklist.csv` (`--worklist`), rewritten from the whole ledger at the end of
  every run. It lists the panos whose **exact** band is deeper than `--min-band` (default
  `EDGE_BAND_MAX_FRACTION`), with `pano_id, width, height, bottom_band, right_band, near_bottom_band,
  near_right_band, side`. On a folder whose panos are the provider's own files the work-list lists camera caps:
  most of juneau-ak's and richmond-va's Mapillary panos are on it (the calibration's D3). **It is only as
  whole as the ledger**: a run that leaves panos unreached writes the bands of the panos ledgered so far and
  prints `WARNING: N unreached; the work-list is partial`. The first budgeted sweep after a ledger is set
  aside therefore replaces a complete work-list with a partial one; keep a copy, or let the re-sweep finish,
  before acting on it.

**Idempotent and resumable.** A pano whose ledger row still matches its size and mtime is not decoded again,
so a re-run over a finished store costs one `stat` per pano. A pano swapped since then is scanned afresh. A
pano that is not a readable JPEG is reported `FAILED` and left unledgered, so the next run tries it again,
and the run exits 1. The summary line splits the panos it examined into: with a band, without one, already
ledgered, failed and unreached. Like `downscale_panos.py`, run it on the host that owns the store, not over
sshfs. The store is enumerated with `walk_store_panos()`, so display copies and crops trees are never read as
panoramas.

**What the work-list is for.** The work-list does two jobs:

- Its `pano_id, width, height` columns are what `refetch_panos.py --worklist` reads. The width and height are
  the stored frame, so the pass sees no `dims_changed`. Be aware that refetch's gates were built for the
  `fover` pass. A pano stored after `--fixed-after` is `already_clean` by its mtime and is never fetched.
  And a D4 pano's stored frame *is* the wrong frame, so a re-fetch at that frame stitches the same band and
  is refused `too_black`. Repairing one needs the app's frame corrected first.
- The same ids name the crops cut from these panos. An existing crop is the cropper's resume marker and is
  never re-cut on its own, so re-cutting one is a person deleting it and re-running the cropper. No tool here
  deletes a crop ([the store is an archive](#the-store-is-an-archive-not-a-cache)).

## When the depth phase stands itself down

Several things stop depth without stopping the run (the latch has two sources, the depth phase and the
image phase), and they look identical from `log.csv` (all five depth columns are `0`), so read stdout or
`scrape.log` rather than the row. Each one is also a
[condition](downloader.md#a-city-can-finish-ok-and-still-fail-the-night) that **fails the night** (#161): the
city stays `ok`, but the queue exits 1 and the night's message carries one line per code.

| what you see | code in the night's message | what happened | what to do |
|---|---|---|---|
| `WARNING - Google refused this host N hours ago, so the depth phase is standing down` | `depth-stood-down` | An earlier run on this host was blocked, and the **block latch** is still fresh. If an `IMAGEDOWNLOAD: WARNING - Google refused a photometa request` line comes before it in the same output, *this* run was refused: that is the third row, not this one. Every city skips depth at **zero requests** until it expires (6 h). GSV images still download meanwhile, but on probation (one refused pano stops them) and with every zoom from the tile probe rather than photometa. | Nothing, usually. It is the fleet declining to walk back into the same wall. If it persists past a day, look for a captcha/consent interstitial from this IP. It alarms even on a night nothing was refused, because the latch outlives the window: a stand-down at 19:00 is a refusal the queue never saw (a manual backfill, say). |
| `WARNING - the depth phase stopped early because Google stopped answering` | `depth-refused` | *This* run was refused. It set the latch, so the next city will skip rather than rediscover. | Check for a rate limit before the next night. The pacer backed off for the rest of that run and forfeited the standing the next run would have inherited, so once the latch expires the next city opens at `depth_start_interval` again. A 5xx storm on photometa is not this row (#177): it counts as network failures and reads as the `depth-breaker` row, in a 12-minute slot usually as `N network; ended_on_budget`, because each failure takes about 30 s. |
| `IMAGEDOWNLOAD: WARNING - Google refused a photometa request`, then the first row's line with `0.0 hours ago` | `depth-stood-down` | *This* run's GSV image phase was refused on its per-pano photometa request ([#74](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/74)). It set the latch and forfeited the earned depth pace; the rest of the image phase takes its zooms from the tile probe and still downloads. If the line says the latch *could not be written*, nothing else on this host stands down for it. A 5xx storm on photometa is not this row: it reads `photometa did not answer` and latches nothing. | As the row above: check for a rate limit before the next night. |
| `WARNING - Google refused 3 GSV panos in a row (HTTP 429)` earlier in the same run, then the latch line above | `depth-stood-down` | The **image phase's** push-back breaker tripped and set the latch itself ([below](#when-google-pushes-back-on-the-image-phase)). Unlike the other rows the city does not stay `ok`: the trip puts `gsv` in the tripped set, so it exits 1 and is booked `failed`. | As for the row above: the same host, the same refusal, seen from the tile endpoint instead. |
| `WARNING - the depth phase stopped early after 25 consecutive failures (…)`, or `WARNING - the depth phase ran out of budget during N consecutive failures (… network; ended_on_budget)` | `depth-breaker` | 25 transient failures in a row, or, with `ended_on_budget` in the brackets, at least 5 network failures in a row still going when the budget stopped the phase (#177). The second is the shape a prompt failure takes inside a 12-minute slot: a Google 5xx storm (about 30 s per failure), a refused connection or a DNS error. A **timeout-shaped** outage (photometa blackholed, no answer at all) costs up to ~211 s per failure, reaches about 4 failures in a slot and stays below the floor of 5, so it is **not** booked and raises no condition; a full outage usually still alarms through the image phase (`images-no-success`), but a photometa-only blackhole does not. The breakdown in brackets says whether they were the store or the network. Either way the depth stop is `consecutive-failures`, so the depth phase does not earn the city an extra pass that night; an image-phase budget stop (`image_stop: max-runtime`) in the same run still does, by design. Neither one latches. | `storage` dominant: the store is full or unmounted. `network`/`unexpected`: look at the last error before blaming Google. `ended_on_budget`: check this host's network, then Google's status. A last error reading `too many 50x error responses` (urllib3 writes the actual status, e.g. `too many 503 error responses`) is Google's outage, not a refusal. |
| `WARNING - cannot read the depth ledger` / `cannot write the depth ledger` | `depth-ledger-unusable` | `depth_log.csv` could not be opened **or parsed**: an I/O error, or a field longer than `csv.field_size_limit()` (131,072 characters by default), which is what a crash that wrote junk into the file looks like ([#189](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/189)). The phase sat the run out rather than re-request the whole corpus against a sick store; the image phase ran as usual. One undecodable byte or a run of NULs is not this, on any Python version: it costs that one row, and that pano is re-checked (one request only if the row was `unavailable`; a `saved` one re-ledgers from its artifact). | `cannot write`, or `cannot read` with an OS error: check the mount and the file's permissions. `cannot read` with `field larger than field limit`: [repair the ledger by hand](#repairing-a-ledger-the-phase-cannot-read). Nothing repairs it for you, so the condition recurs every night until you do. |
| `WARNING - streetlevel is not importable` | `depth-unavailable` | The interpreter the runner ran under cannot import `streetlevel`: a missing or half-written install. | Reinstall `requirements.txt`, then `requirements-nodeps.txt` with `--no-deps`, into `.venv` (see [Deploying](#deploying)). |

The latch is a file in the system temp directory, **not on the store** — it records this host's standing
with Google, and the storage directory a run is given belongs to a single city. `--depth-block-latch PATH`
moves it, for both phases. To clear one by hand, delete the file; a missing, unparseable or implausibly
future-dated latch all mean "not blocked", because a latch nobody can read must never be able to stand the
whole fleet's depth phase down indefinitely.

Beside the **default** latch lives the pacer's **earned standing** (`sidewalk-depth-pace`,
`--depth-pace-state PATH` moves it — the two paths are independent, so moving the latch alone leaves this
file in the temp directory): the request interval and clean streak the last run on this host earned, which
the next run opens at instead of ramping down from `depth_start_interval` again. Deleting it costs one ramp
(~1,400 requests); an unreadable, `NaN`, or day-old file is ignored the same way, and so is one nothing can
parse at all. It never holds a value slower than the opening interval, so it cannot be used to slow the
fleet down, only to keep the speed it has already earned. Only Google's own push-back or refusal forfeits it
(since [#74](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/74) including a photometa
refusal met by the image phase) — a
local network blip or one malformed pano slows the running phase down and leaves the file alone, the same
rule the latch follows when it declines to blame a full disk on Google — and a phase that made no
requests writes nothing.

A `sidewalk-depth-pace.lock` sits beside it. The depth phase holds it for its whole duration so exactly one
live process spends the host's standing; a second concurrent phase logs a `WARNING`, paces itself from
scratch and writes nothing. It is advisory (`flock`/`msvcrt`, released by the OS when the holder dies),
never an `O_EXCL` file, for the reason the queue lock is: a lock that outlived a crash would disable the
feature silently and for ever. Deleting it is safe; it is recreated on demand. Only a *contended* lock is
reported as a second phase; a lock file that cannot be opened or a filesystem that cannot lock at all
(`ENOLCK`) is logged to `scrape.log` as `cannot open the pacing lock`, with nothing on stdout, and the run
remembers nothing.

**Do not read a stood-down phase as lost work.** Nothing is ledgered on either path, so every unresolved
panorama is retried on the next run. See
[Depth → Being a good citizen](depth.md#being-a-good-citizen-of-googles-servers).

## When the depth phase saves nothing

A phase that makes requests and saves none of them looks, from the stall check, like a phase that is
working: a failed request is still a request. The [log analyzer](log-analyzer.md#checks) therefore watches
**saves** separately ([#163](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/163)), and
reports a city whose phase has asked at least 10 times on its last 3 *requesting* nights and saved nothing. A
night with no row, or a stand-down's five zeros, is not counted, so a `--skip-depth` rollback followed by one
bad night does not fire. It has two arms, and `log.csv` can only tell them apart across two runs, because an
`unavailable` verdict is ledgered at once and comes back as the next run's skip (field 15) while a transient
failure never does:

| what you see | what happened | what to do |
|---|---|---|
| 🟡 `Depth phase saved nothing on the last N nights it made requests … retry` | Every request failed **transiently**: the consecutive-failure breaker (network, a full or unmounted store), Google refusing requests, or a payload the decoder chokes on. Nothing was ledgered. | Read the `DEPTHDOWNLOAD` lines in `scrape.log` for the cause. No panos are lost; they retry once it is fixed. |
| 🔴 `Depth phase saved nothing … and is writing panos off` | The ledger grew by at least half of the failures: they are being written as **`unavailable`**, which is permanent. Measured shape: upstream drift (a `streetlevel` or depth-payload change) that makes every pano's depth read as absent, so the whole corpus is written off at ~1,900 panos a night while the stats line shows a healthy rate. | Stop it tonight, then scrub the ledger — below. |

**Scrubbing the ledger after a write-off.** A false `unavailable` row costs that pano its depth for ever (it
is never re-requested); removing a true one costs one request. So err towards removing.

1. **Stop the depth phase:** put `--skip-depth` back after the `--` in the cron line
   ([Rolling back](#rolling-back-smallest-blast-radius-first)). If a queue is running, let it finish or stop it
   the way that section describes.
2. **Copy the ledger first**: `cp -p depth_log.csv depth_log.csv.bak-$(date +%F)` in the city's store
   directory.
3. **Find the last save.** Nothing was saved during the barren span, so its rows are the file's tail:

   `awk -F, '{ sub(/\r$/, "") } $2 == "saved" { n = NR } END { print (n ? n : 1) }' depth_log.csv`

   prints the line number of the last `saved` row (or `1`, the header, if the city never saved), and
   everything after it is the span's `unavailable` rows — the false ones, plus at most a few genuine verdicts
   from the night the drift began. **`depth_log.csv` has CRLF line endings** (`csv.writer`'s default; unlike
   the image ledger, the depth ledger does not override it, and production files are all CRLF, so it stays
   that way). That is why this is not a `grep ',saved$'`: on Linux `$` does not match before the `\r`, so the
   grep finds nothing on the box — while Git Bash on Windows strips the CR and matches, so a dry run on a
   desktop passes. `tests/test_depth_phase.py` runs this exact line against a ledger the depth phase wrote.
4. **Truncate after that line**: `head -n <line> depth_log.csv > depth_log.csv.new && mv depth_log.csv.new
   depth_log.csv`. Before the `mv`, check the line count it drops: about the CRITICAL's written-off figure
   plus the newest run's field 14, whose verdicts the report could not see yet.
5. **Fix the cause, then do one hand run** of that city (`scrape_queue.py … --only <city_id>`) and read its
   `DEPTHDOWNLOAD: Completed …` line: it should be saving again before `--skip-depth` comes off the cron line.

Repeat 2–4 for every city the report flags; drift hits the whole fleet at once, so expect all of them. A
small city can be written off entirely in one night — its phase then walks its whole list, which the analyzer
cannot tell from a finished backfill — so after drift, check every city's `depth_log.csv` for a tail of
`unavailable` rows since the date the large cities name, not only the flagged ones.

### Repairing a ledger the phase cannot read

`depth-ledger-unusable` with `field larger than field limit` in its detail means one line of the city's
`depth_log.csv` is junk that `csv` refuses to parse: a run of binary from a crash mid-append, longer than the
limit with no line break in it. (A NUL, a stray `"` or an undecodable byte costs only its own row, and is not
this.) The depth phase leaves the file exactly as it found it and sits every night out until the line is gone —
no tool moves or truncates the ledger, because it is store state
([#189](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/189)). The image phase is not
affected. In the city's store directory:

1. **Copy the ledger first**: `cp -p depth_log.csv depth_log.csv.bak-$(date +%F)`.
2. **List every line that is not a ledger row:**

   `LC_ALL=C tr -d '\r' < depth_log.csv | LC_ALL=C grep -naEv '^(pano_id,status|[A-Za-z0-9_-]+,(saved|unavailable))$' | cut -b1-120`

   prints each offending line's number and its first 120 bytes. The `tr` is for the CRLF line endings (the
   scrub's step 3, above); it removes characters, never lines, so the numbers are the file's. A torn row
   (`aaaa` with no status) is listed too: it is harmless, but deleting it costs nothing. `LC_ALL=C` makes
   each tool that reads the junk treat it as bytes, not characters, so macOS's BSD `tr` and `grep` do not
   refuse the undecodable byte the recipe exists to find (`tr: Illegal byte sequence`, empty output), and
   `cut -b` counts bytes in every locale
   ([#219](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/219)).
3. **Delete those lines** with the numbers from step 2:

   `cp -p depth_log.csv depth_log.csv.new && LC_ALL=C sed '<N>d;<M>d' depth_log.csv > depth_log.csv.new && mv depth_log.csv.new depth_log.csv`

   The `cp -p` is there so the replacement keeps the ledger's mode bits, whatever they are on the store: the
   phase creates the file group-writable (0664, `os.chmod` in `download_depth_maps`) so other lab users' runs
   can append to it, and a file `sed` created on its own would take your umask instead. It cannot keep the
   owner, so run step 3 as the account the nightly run writes the store with, or compare `ls -l` against the
   step 1 copy afterwards. Writing a new file and moving it into place also keeps [the archive rule](#the-store-is-an-archive-not-a-cache) —
   nothing is edited in place, and the step 1 copy still stands — and avoids `sed -i`, whose syntax differs
   between GNU and BSD `sed`. Re-run step 2; it should print nothing.
4. **What it costs:** a deleted `saved` row costs no request — the artifact is on disk and the next run
   re-ledgers it without asking Google. A deleted `unavailable` row costs one request. The next night's depth
   phase runs as normal and the condition stops.

`tests/test_depth_phase.py` runs steps 2 and 3, verbatim from this page, against a ledger the depth phase wrote
with junk spliced in.

### Repairing an image ledger the phase cannot read

| what you see | code in the night's message | what happened | what to do |
|---|---|---|---|
| `IMAGEDOWNLOAD: WARNING - cannot read the image ledger` (`STOREPULL:` in [store mode](downloader.md#pulling-from-the-project-sidewalk-pano-store)) | `image-ledger-unusable` | `pano_id_log.csv` could not be opened **or parsed**: an I/O error, or a field longer than `csv.field_size_limit()` (131,072 characters by default), which is what a crash that wrote junk into the file looks like ([#203](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/203)). The image phase sat the run out without attempting a pano; the depth phase ran as usual. The `log.csv` row has fields 7–11 **blank**, not `0` (field 12, the phase's duration, is filled; field 20 is blank), and the city's exit code is unchanged: the condition is what fails the night. One undecodable byte, a NUL, a stray `"` or a torn row is not this, on any Python version: it costs that one row, and that pano is attempted again. | `cannot read` with an OS error: check the mount and the file's permissions. `field larger than field limit`: repair the ledger by hand, below. Nothing repairs it for you, so the condition recurs every night until you do. |

Why sit out rather than scrape on: the alternatives are to read the rows before the bad line, or none at all,
and both send every pano the reader missed back to its provider, every night until the file is repaired. That
includes the permanent `downloaded=0` verdicts, the ones a provider has already said it has nothing for. It is
the depth ledger's policy ([#189](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/189)), and the same file rule: no tool moves or truncates the ledger, because it
is store state. In the city's store directory:

1. **Copy the ledger first**: `cp -p pano_id_log.csv pano_id_log.csv.bak-$(date +%F)`.
2. **List every line that is not a ledger row:**

   `LC_ALL=C tr -d '\r' < pano_id_log.csv | LC_ALL=C grep -naEv '^(pano_id,downloaded(,fetched_at)?|[A-Za-z0-9_-]+,(0|1)(,([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}[+-][0-9]{2}:[0-9]{2})?)?)$' | cut -b1-120`

   prints each offending line's number and its first 120 bytes. The pattern accepts both
   [legal widths](#fetched_at-and-the-two-row-widths) and both headers: `<id>,<0|1>`, and
   `<id>,<0|1>,<stamp>` where the stamp is the `log_timestamp()` rendering
   (`2026-09-10 11:04:05.123456-07:00`) or blank (a `skipped` verdict). Ids are GSV, Mapillary and Panoramax
   ids alike, all within `[A-Za-z0-9_-]`. `LC_ALL=C` makes those ranges mean ASCII and lets `tr`, `grep` and `sed`
   read binary junk byte by byte on BSD tools too (macOS,
   [#219](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/219)), and `cut -b` counts bytes in
   every locale; the `tr` removes characters, never lines, so the numbers are the file's. A torn row, or a float
   such as `1.0` from the old rewrite path, is listed too. One torn before its verdict (`abc` or `abc,`) the
   reader already skips, so deleting it costs nothing; one torn inside its stamp (`abc,0,2026-09-10 11:0`) the
   reader still counts, since the id and the verdict are intact, so deleting it un-ledgers that pano: a `1`
   re-registers at zero requests, a `0` costs one attempt. Keep such a row if that matters, or delete it and
   accept the cost.
3. **Delete those lines**, with the numbers from step 2:

   `cp -p pano_id_log.csv pano_id_log.csv.new && LC_ALL=C sed '<N>d;<M>d' pano_id_log.csv > pano_id_log.csv.new && mv pano_id_log.csv.new pano_id_log.csv`

   The `cp -p` first is what keeps the file's mode: the ledger is group-writable (`0664`) so that other lab
   users' runs can append to it, and a file `sed` created on its own would take your umask instead. Re-run
   step 2; it should print nothing.
4. **What it costs:** nothing the reader was using, since it could not read the file at all. If the junk
   overwrote real rows, those panos are now unledgered: a `1` whose `.jpg` is on disk is re-registered as
   `skipped` at zero requests (blank stamp), and a `0` costs one attempt. The next night's image phase runs
   as normal and the condition stops.

`tests/test_download_runner.py` runs steps 2 and 3, verbatim from this page, against a ledger with both row
widths and junk spliced in.

## When the image phase stops trusting a source

A `downloaded=0` row is permanent and is only undone by hand-editing `pano_id_log.csv` on the store, so the
image loop stops writing them once one source produces three in a row (fifty for GSV)
([#113](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/113),
[#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166)):

```
IMAGEDOWNLOAD: WARNING - 3 consecutive permanent failures from source mapillary. That is a condition of the
run, not of the panos, so nothing more from this source is ledgered tonight.
IMAGEDOWNLOAD: WARNING - breaker tripped for mapillary; 214 pano(s) were left unattempted and nothing was
ledgered for them, so they retry next run. Check that source's credentials before the next run, then look
for false downloaded=0 rows in pano_id_log.csv.
```

**What to do.** Check the source's credentials first — the condition this guards is a token that has lost
the scope it needs, which Mapillary can answer by omitting the image URL from an otherwise healthy record
rather than by erroring.

Then repair the ledger. **Exactly two** false `downloaded=0` rows are written before the breaker has enough
evidence to fire — the threshold is 3 and the tripping verdict is withheld — and since only a *success*
resets the count, those two are always the tripped source's last two rows, adjacent. Nothing else in the run
is damage.

They are **not** necessarily the last rows *in the file*. Only the tripped source stops; a city carrying both
GSV and Mapillary keeps downloading and ledgering GSV afterwards, so the tail can be thousands of GSV rows.
`pano_id_log.csv` has no source column, so match on the id shape — Mapillary ids are
all-numeric, GSV's are base64 (22 characters, or longer and beginning `CAoS` for a user photosphere, #223),
Panoramax's are UUIDs. Delete those two rows, fix the credentials, and the next run picks up everything the breaker skipped, because none of it was ledgered.

The run **exits nonzero**, so `scrape_queue.py` books the city as `failed` and the night's message
([Hearing about a bad night](#hearing-about-a-bad-night)) carries the queue summary.
Only the tripped source stops: a city carrying both GSV and Mapillary panos keeps downloading GSV. `log.csv`
is unchanged — its fields are counts of work and the breaker is not one of them, so stdout, `scrape.log`
and the exit code are where this lives.

**GSV's threshold is 50, not 3** ([#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166)):
7.9–8.4% of a large GSV city's ledger is a permanent verdict (retired imagery), so three in a row is routine
there rather than evidence — about every 1,700 panos at 8.4%, and far more often in a first-night backfill
or a re-admitted backlog, where the retired share is that backlog's own (unmeasured; it could be much higher
than the fleet's ~52% for labelled panos). What the entry guards is the cbk endpoint answering black 200s
across the board, which would otherwise write off the city's whole unattempted GSV backlog in one night (the
other shapes of a dead cbk, and the switch to another endpoint:
[If the cbk tile endpoint dies](#if-the-cbk-tile-endpoint-dies-moving-to-streetviewpixels-pa)). A
GSV trip prints the same two lines with `source gsv`, and its summary points here instead of at credentials
(cbk tiles have none). It costs **49 false rows per city per night**, not two — and the bound is per city
and per night, not cumulative: a fleet-wide outage costs 49 in every GSV city that runs, and the same again
every night until it is fixed. Before deleting anything, decide whether it was that outage or a natural
streak in a heavily retired backlog: an outage shows up in every GSV city that night, and in an outage a
sample of the ids still opens in Street View (they were not retired). A natural streak's rows are true
verdicts and stay; report it, because the 50 is provisional and is re-sized from exactly that measurement.
For an outage, the night's GSV write-offs are the `0` rows with 22-character ids stamped that night. The
night starts at 19:00 Pacific and the stamp is host-local, so one night's rows carry **two** calendar dates;
filter on both (or take the run's start from the city's `log.csv` row and filter from there):

```
awk -F, '$2 == 0 && length($1) == 22 && $3 ~ /^2026-10-0[67]/' pano_id_log.csv
```

Delete those rows (the withheld 50th was never written) and the next run re-attempts them. Do not try to
separate the true retired verdicts stamped earlier that night from the false ones: deleting a true `0` row
is harmless (the re-attempt costs one photometa plus two probe requests and lands the same verdict).
(GSV also has a different breaker, for Google refusing the host:
[When Google pushes back on the image phase](#when-google-pushes-back-on-the-image-phase).) The
table is per source, in `DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES`; a source with no entry is
unlimited, so **a new source declares its own threshold or gets no breaker at all**.

**Mapillary and Panoramax both carry 3.** They fail differently, so the first thing to check differs: a
Mapillary trip points at the token, while **Panoramax is keyless and has no credential to check**. There,
look at the catalog instead — `api.panoramax.xyz` answering 404 for pictures that exist (a renamed endpoint,
or a CDN), an instance that has stopped publishing `hd` renditions, or the app's own 360° filter having
stopped holding, which would hand this scraper the third of the Bayonne bbox that is flat 92° photographs.
The repair is the same either way: delete the tripped source's last two `downloaded=0` rows and re-run.

**Only a success resets the count.** Not a transient failure and not a skip. A transient reset was the first
version of this and it defeated the breaker on the fault it was built for: Mapillary answers "does not exist
or missing permissions" with a 400, which raises, and every retired image answers that way on *every* run
forever, because a transient is never ledgered and so is a candidate again the next night. Those raises,
shuffled among the live panos, would reset the count constantly — the run would write false permanent rows
for most of the live panos and might never trip. A raise is not evidence that the source is answering
honestly; it is no evidence about the source at all.

## When Google pushes back on the image phase

A tile answered HTTP 429 or 403, or landed on Google's `/sorry/` or consent interstitial (whatever status
the interstitial itself answered with), is **push-back**, not a transient ([#162](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/162)). It is never
retried, the rest of that pano's tiles are abandoned (at most `thread_count` requests were in flight), and
the pano gets exactly one line in `scrape.log`:

```
IMAGEDOWNLOAD: Failed to download pano <id> (HTTP 429): refused by Google: tile (3, 1) answered HTTP 429; 8 of
512 tile requests made, the rest abandoned
```

The zoom probe, which every GSV pano meets first, reads the same way. A probe answered 403 (which since
[#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166) raises rather than handing back a body) is `(HTTP 403)`; one
whose retry policy gave up on 429s is `(HTTP 429)`, with urllib3's message after it; one that landed on the
interstitial, at any status, is `(interstitial)`. A probe that gave up on 5xx **without** an interstitial
anywhere in its path does **not** count: that is Google being ill, not Google refusing us, and latching the
fleet over an outage would stand every city's depth down for six hours. Neither does any other non-200
(404, 410): it stays an ordinary failure, retried next run.

Three refused GSV panos in a row stop GSV images for the rest of that run:

```
IMAGEDOWNLOAD: WARNING - Google refused 3 GSV panos in a row (HTTP 429). Stopping GSV images for this run.
Block latch /tmp/sidewalk-depth-blocked written, so the depth phase stands down too.
IMAGEDOWNLOAD: WARNING - Google pushed back on GSV imagery (HTTP 429); 4210 pano(s) were left unattempted and
nothing was ledgered for them, so they retry next run. No ledger repair is needed. Check this host for a rate
limit before the next run; the depth phase stands down while the block latch /tmp/sidewalk-depth-blocked is fresh.
```

What that means, and how it differs from [the #113 breaker](#when-the-image-phase-stops-trusting-a-source):

- **No ledger repair.** A push-back is never a verdict, so nothing was ledgered for the refused panos and
  nothing is withheld. The trip costs zero false rows.
- **The city is booked `failed`** — the run exits 1 through the same tripped-sources channel — and its run
  summary says `image_stop: blocked`, so `scrape_queue` does not spend an extra pass on it. A budget stop
  later in the same run (another source's pano reaching `--max-runtime`) does not overwrite it.
- **Depth stands down too.** The trip writes the block latch and forfeits the depth pace this host had
  earned, because tiles and photometa leave the same IP: the same run's depth phase, and every city after it
  for 6 hours, skips depth at zero requests ([above](#when-the-depth-phase-stands-itself-down)). If the latch
  cannot be written (its directory is gone, the disk is full), both lines say `could not be written` instead,
  and nothing else stands down: not this run's depth phase, and not the next city.
- **A fresh latch means probation, not a stand-down.** Any image phase starting while the latch is fresh
  (whoever wrote it) prints `GSV images run on probation - one refused pano stops them` and runs normally; the
  first refused GSV pano trips the breaker instead of the third. Images are never skipped on the latch alone —
  the depth phase writes it after a single photometa refusal, and that must not stop every city's images.
- **Only a GSV success resets the count.** A timeout, a 404, a skip, a permanent verdict and any other
  source's outcome neither count nor reset. Other sources keep downloading after a GSV trip.

**What to do.** Look for a rate limit or a captcha on this host's IP before the next night. The count per
city is `grep -cE "Failed to download pano \S+ \((HTTP [0-9]+|interstitial)\)" */scrape.log`.

**403 is push-back by analogy, not by measurement.** The retained `scrape.log*` files (2026-09-27, each city's
last ~40 MB) hold no tile 403 and no tile 429 at all, only 55 retried 503s, every one of which recovered; so
the classification rests on how the depth endpoint behaves, not on data from this one. If the same pano id
keeps turning up as `(HTTP 403)` night after night, rather than many ids in one burst, 403 is a per-pano
answer, not a refusal, and should leave `TILE_PUSHBACK_STATUSES`: under a fresh latch one such pano near the
head of the shuffled list would trip probation and rewrite the latch every night.

## When Mapillary refuses the image phase

Mapillary has its own stop, beside Google's and independent of it
([#239](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/239)). It counts two shapes
(`mapillary.pushback_reason`): a 429 that survived the session's five retries, and the token refused (an
error envelope with code 190, on a 4xx or a 200; type `OAuthException` alone is not enough, because Meta files
its rate-limit codes under it too). A refused token answering 5xx exhausts the retries and is not counted. Three Mapillary panos in a row refused
that way stop Mapillary images for the rest of the run:

```
IMAGEDOWNLOAD: WARNING - Mapillary refused 3 panos in a row (HTTP 429). Stopping Mapillary images for this run.
IMAGEDOWNLOAD: WARNING - Mapillary refused this run (HTTP 429); 214 pano(s) were left unattempted and nothing
was ledgered for them, so they retry next run. No ledger repair is needed. Wait before the next run; a
standalone run is safe to resume, since nothing was ledgered.
```

For a refused token, the summary says `(token refused)` and `Replace MAPILLARY_ACCESS_TOKEN before the next
run`. How it differs from Google's:

- **No latch, no probation, no depth stand-down.** The depth phase never asks Mapillary for anything, and a
  Mapillary refusal says nothing about this host's standing with Google.
- **The city is booked `failed`** (exit 1, through the tripped-sources channel), and `image_stop` is **left
  alone**, not set to `blocked`: a later budget stop is still recorded, and `images-no-success`'s budget arm
  stays live for a mixed city's GSV panos.
- **No ledger repair**, as for Google's: a refusal is never a verdict.
- **Only a Mapillary success resets the count.** A 5xx storm, a timeout, a retired image's 400 (code 100,
  subcode 33), a skip, a permanent verdict and other sources' outcomes neither count nor reset. GSV keeps
  downloading after a Mapillary trip, and the reverse.
- **`Retry-After` is ignored** for Mapillary's session (`common.retrying_session(respect_retry_after=False)`),
  so a 429 costs about 30 s of fixed backoff rather than up to six hours inside one request, which neither
  `--max-runtime` nor this stop could see. Panoramax keeps the default.
- **Rate-limit envelope codes are logged, not counted.** Meta's Graph API documents envelope codes for rate
  limits (4, 17, 32, 613, an 80000 series); whether Mapillary uses them is unmeasured. Every non-200 Graph
  answer with an envelope writes an INFO line, `Mapillary answered <status> for <id>: type=... code=...`, so
  the first such refusal is measured. If one turns out to be a refusal, raise it as its own type in
  `mapillary.download_single_pano` and count that type in `pushback_reason`, as the token refusal is.

## If the cbk tile endpoint dies: moving to streetviewpixels-pa

This section replaces [#205](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/205), the
deferred endpoint switch; its history and the original checklist are in
[#181](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/181), under "Part 2: the endpoint
switch". Nothing here is done ahead of time: the switch waits until cbk fails.

**What depends on cbk.** Every GSV tile request goes to `maps.google.com/cbk?output=tile`: the stitcher's
fan-out, the two-tile zoom probe (`_probe_zoom`, the fallback when photometa cannot choose the zoom) and
`frame_covers_pano`. All three build their URLs with `tile_url` in `sidewalk_panorama_tools/gsv_tiles.py`, the one
builder, from `CBK_BASE_URL` ([#222](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/222) step 2). Photometa (the zoom choice, and the whole depth phase) and `CAoS` user photospheres
([#223](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/223), one request to the photo host)
do not use cbk, and keep working when it dies. `streetviewpixels-pa.googleapis.com/v1/tile`, the endpoint
`streetlevel` uses, has served byte-identical tile bodies since `fover` was dropped
([#73](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/73)), so switching would change no
stored data. It is deferred because every safety check in the image phase was measured against cbk.

**What a dead cbk looks like.** Three shapes, each raising a different alarm, and none of them names cbk:

- **5xx, 404 or 400 everywhere.** Each is a raise, so
  [`images-no-success`](downloader.md#a-city-can-finish-ok-and-still-fail-the-night) fires, but only in a city
  where no attempt was answered. A city whose Mapillary, Panoramax or photosphere attempts were answered stays
  silent; there, the tell is GSV's `Failed to download pano` lines in `scrape.log` with no GSV pano landing.
- **403, 429 or an interstitial everywhere.** That is [push-back](#when-google-pushes-back-on-the-image-phase):
  the breaker trips, writes the block latch, and the depth phase stands down for 6 hours. From the logs it
  cannot be told from a rate limit on this host; it points at cbk when it happens in every GSV city, night
  after night, and the host's IP shows no rate limit or captcha.
- **Black 200s everywhere.** The silent one: cbk answers an out-of-range tile with a black 200, so a dead
  endpoint serving black looks exactly like a retired pano. The
  [#113 GSV breaker](#when-the-image-phase-stops-trusting-a-source) trips at 50
  ([#166](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/166)) and leaves 49 false
  `downloaded=0` rows per city per night. A trip in many GSV cities on the same night is the signal; that
  section has the recipe for deleting those rows.

**Before switching** ([#181](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/181)'s checklist, condensed):

1. **Pin the new endpoint from real bytes first.** cbk's out-of-range answer, a 200 with an all-black JPEG, is
   pinned in `tests/test_gsv_tile_contract.py` (committed real bytes plus an opt-in live check), and
   `frame_covers_pano`, `_probe_zoom`, `_reject_mostly_black_stitch` and the failed-tile handling all rely on
   it. Probe what `streetviewpixels-pa` answers for an out-of-range and a blank tile (the same, a 404, or
   something else), pin it the same way before any code moves, and re-validate `_probe_zoom`'s blank-tile check
   against it.
2. **Push-back.** `TilePushbackError`, `pushback_reason` and `_BLOCK_URL_MARKERS` were measured against cbk and
   Google's interstitial ([#162](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/162)).
   Re-check what a 429, a 403 and an interstitial look like on the new host.
3. **Headers, `cb_client` and proxies.** The fan-out rotates the headers and honours the proxies that
   `gsv_tiles.configure()` takes from `config.headers_list` and `config.proxies`; both must carry over, and
   `cb_client` takes the new endpoint's value.
4. **Cost.** Tiles per pano do not change and the bodies are byte-identical, so bytes per pano should not
   either. Confirm on a sample before switching the fleet.
5. **One URL builder.** The new query shape differs (`cb_client=maps_sv.tactile&panoid=...&x=...&y=...&zoom=...`).
   `tile_url` is the one builder, so the switch changes `CBK_BASE_URL` and that function's query shape in one
   place, and the endpoint cannot differ between the probe, the frame check and the fan-out:
   `tests/test_gsv_tiles.py` asserts that all three build with it and that no second builder exists. Keep it so.

**Done when:** `streetviewpixels-pa`'s out-of-range, blank and push-back answers are pinned from real bytes;
every tile URL (probe, frame check, fan-out) still comes from `tile_url`, and `tests/test_gsv_tiles.py` still asserts it; a sample of panos
stitched on both endpoints compares byte-identical, or every difference is explained; and
`docs/downloader.md`, this page and `CLAUDE.md` describe the endpoint as it is.

## What healthy looks like

A mature city settles into: `image_success` small or zero most nights, stable `image_fail`, and
`image_skip ≈ image_total`. The [log analyzer](log-analyzer.md) encodes the rest of the heuristics, including
what "stale" and "ended early" mean in practice.

During the depth backfill, add: `depth_skip + depth_success` (fields 15 + 13, [what the ledger
holds](#reading-the-backfill-from-the-row)) climbing night over night towards field 19, and `depth_fail`
large but *stable* — it counts `unavailable`, which is permanent and expected, so it is not an alert signal.
The split goes to stdout and `scrape.log`. The analyzer's stats line puts it in one clause:
`depth 1,753/183,680 (1.0%) · +590 panos/night · ~308 nights left`.

## Operating the production host

The nightly scrape runs on one small cloud instance (Ubuntu 24.04 / Python 3.12, the CI baseline) with the repo
at `/srv/sidewalk-panorama-tools` on `master`, its virtualenv at `.venv` (a symlink:
[Rebuilding the venv](#rebuilding-the-venv)), the pano store sshfs-mounted at
`/mnt/panostore` by a systemd mount unit, the city manifest at `/etc/sidewalk/cities.csv`, and the one crontab
line from [Nightly deployment](downloader.md#nightly-deployment). Which instance, its addresses and who holds
which key are deliberately **not** here; they live in the team's private planning repo, next to the rest of the
account-level detail.

The crontab line calls a bare `aws`, and cron's `PATH` is `/usr/bin:/bin`. Ubuntu 24.04 has no `awscli` package,
so AWS CLI v2 is installed with Amazon's installer and `--bin-dir /usr/bin`.

### Deploying

Merging to `master` changes nothing on the host until someone pulls — it sat 13 merged PRs behind for eleven
days in September 2026. A deploy is:

```bash
cd /srv/sidewalk-panorama-tools
git status --short                                     # must be empty: a local edit (config.py has carried them) aborts the pull
before=$(git rev-parse HEAD)
git pull --ff-only
git log --oneline -1                                   # what is live now
git diff --stat "$before" HEAD -- requirements.txt requirements-nodeps.txt constraints.txt   # non-empty -> both installs:
#   .venv/bin/pip install -r requirements.txt -c constraints.txt
#   .venv/bin/pip install --no-deps -r requirements-nodeps.txt -c constraints.txt
diff <(.venv/bin/pip freeze | sort -f) <(grep -v '^#' constraints.txt | grep . | sort -f)   # must print nothing (see below)
.venv/bin/python -m py_compile DownloadRunner.py scrape_queue.py downloaders/*.py
.venv/bin/python -c "import DownloadRunner, scrape_queue, cron_notify"
.venv/bin/python -c "from streetlevel import streetview"
```

The order matters twice: the requirements check comes *before* the import check, because a new dependency
fails the import first and reads as a broken deploy; and it diffs against a captured SHA rather than `HEAD@{1}`,
because a pull that brought nothing leaves `HEAD@{1}` pointing at the deploy before, so the diff would report the
previous deploy's changes again. The installs are two lines, in that order: `requirements.txt`, then
`streetlevel` alone from `requirements-nodeps.txt` with `--no-deps`, so that the torch and CUDA wheels it declares
stay off the box ([#237](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/237)). `constraints-ci.txt` is not in the diff:
the box never reads it. Both take `-c constraints.txt` so the box gets the versions CI tested
([Refreshing `constraints.txt`](#refreshing-constraintstxt)). Neither is ever `-U`: an upgrade is a change to the
pins, made in a PR and tested by CI, not something the box picks up from PyPI on its own.

The `diff` is the check that the installs did what they should: since #237 the venv's `pip freeze` is exactly
`constraints.txt`, so it prints nothing. A line marked `<` is a package the venv has and the pins do not (a
`streetlevel` installed without `--no-deps` brings `pyequilib`, `torch` and the CUDA wheels back that way); `>`
is a pin the venv lacks or holds at another version (line 2 run without `-c` installs a newer `streetlevel`). The
last line catches
the one mistake the freeze cannot show as clearly, `streetlevel` missing because line 2 was not run.

**An install that changes a pin `streetlevel` also requires prints a red `ERROR:` block and exits 0.** Since #237,
moving the pin of `aiohttp`, `requests`, `numpy`, `pillow`, `pyproj`, `scipy`, `pyexiv2` or either converter makes
pip print `ERROR: pip's dependency resolver does not currently take into account all the packages that are
installed...`, then `streetlevel 0.12.11 requires cython, which is not installed.` and the same for `protobuf`,
`pycryptodome`, `pyequilib`, `pyfrpc`, `pytest` and `pytest-asyncio`, then `Successfully installed`. That is
expected and not a failed check: those 7 are never imported. **Do not install what it names**; `pyequilib` is the
first step back to torch. `pip check` exits 1 naming the same seven. The `diff` above is the check that counts.

- **Pulling while the queue is running is safe; a `pip install` is less so.** Every repo import is at module
  level, so a city already running keeps the code it loaded, the next city starts on the new tree, and the
  queue process itself keeps its old code until the next night. The 2026-09-17 deploy landed with the queue on
  its 30th city. `streetlevel` is the exception: it is imported lazily when the depth phase starts, so a city in
  its image phase while pip rewrites the package loads whatever is half-written. If `requirements.txt`,
  `requirements-nodeps.txt` or `constraints.txt` changed, do the two installs between cities (watch
  `scrape_queue.log` for the `ok`/`failed` line) or when the queue is idle.
  A half-written package that raises `ImportError` now says so on stdout and fails the night as
  `depth-unavailable` (#161) rather than skipping depth silently; one that raises something else still crashes
  the city and books it `failed`.
- **Create the [store marker](#the-store-marker) BEFORE pulling #161.** From that deploy on, a queue that
  finds no `<store-root>/.pano-store` exits 5 having run nothing, so the first night after a deploy without
  it scrapes nothing (loudly).
- **Pull the log analyzer's checkout BEFORE the box takes #182.** #182 widens `log.csv` to 20 fields, and an
  analyzer from before it knows only 18 and 19: it drops every 20-field row as torn (rule 9) and, once the
  newest 19-field row is older than `--stale-days`, reports the city CRITICAL stale — every city at once,
  measured on a mixed 19/20 file. The new analyzer reads all three widths, so running it against the old
  box's 19-field rows is harmless; the other order is the one deploy mistake here that hits the whole fleet.
  The same holds for any later change to the width ([log analyzer](log-analyzer.md)).
- **Roll forward, never back, past 2026-09-17.** [`fetched_at`](#fetched_at-and-the-two-row-widths) widened
  `pano_id_log.csv` to three fields, and a pre-#129 reader skips every three-field row — so every permanent
  verdict recorded since that deploy is re-requested nightly, and a store that has only ever seen the new
  build parses as *empty*. Behaviour rolls back by flag (below), not by checkout.

### Refreshing `constraints.txt`

`requirements.txt` has floors only, so before
[#167](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/167) CI resolved the latest of everything
on every run, while the box kept whatever resolved when its venv was built and recorded it nowhere. CI never tested
what production runs. `constraints.txt` is the box's `pip freeze`, committed:

- **CI's gated job** (`tests.yml`) installs `-r requirements.txt -r requirements-dev.txt -c constraints.txt -c
  constraints-ci.txt`, then `streetlevel` with `--no-deps -r requirements-nodeps.txt` (#237), so every PR is tested
  against production's versions. A constraint only pins a package something else asks for, so the dev-only
  packages neither file pins (pandas, matplotlib, coverage, pytest-cov) still resolve fresh.
- **A weekly job** (`tests-latest.yml`, Mondays 15:00 UTC, or by hand from the Actions tab) installs with no
  constraints and runs the same suite. It never runs on a pull request, so it gates nothing. A red run there
  means a new upstream release breaks the suite, and a fresh install would hit it. Its `pip freeze` step prints
  what it resolved. **It can go quiet in two ways.** GitHub disables a scheduled workflow in a public repo after
  60 days without repository activity; the Actions tab then shows it disabled, and *Enable workflow* turns it
  back on. And a failed scheduled run notifies only the user who last edited the workflow's `cron:` line, so if
  that person has left, nobody hears about it. Look at the Actions tab whenever you look at the fleet.
- **`tests/test_constraints.py`** fails when a `requirements.txt` package has no pin or a pin its specifier
  rejects, so a raised floor and its pin move in the same PR.

**Refresh it** after any install on the box, so the file stays a record of what production runs:

1. On the box: `cd /srv/sidewalk-panorama-tools && .venv/bin/pip freeze > /tmp/box-freeze.txt` (and
   `.venv/bin/python --version`, `git log --oneline -1`, for the header).
2. In a branch: keep `constraints.txt`'s comment header, update its `Source:` line (Python version, commit,
   date), and replace everything below it with the freeze. A freeze of a venv built since #237 has neither
   `pytest` nor `pytest-asyncio`; one showing `torch`, `nvidia-*`, `pyequilib` or `pytest` predates #237 or
   something re-added them, and `tests/test_constraints.py` fails on the GPU stack.
3. Open a PR. CI installs exactly those pins. A red run means the box is running a set the suite fails on,
   which is worth knowing whichever way it is fixed.

Two gaps in this loop are known and accepted:

- **A removed dependency stays pinned.** `pip install` never uninstalls, so a package dropped from
  `requirements.txt` stays in the box's venv, and every refresh pins it again. It is harmless, because a
  constraint never installs anything, but the file slowly drifts from "what production needs" towards "what
  production has". When dropping a dependency, delete its pin (and any pins only it pulled in) by hand in the same
  PR, and `pip uninstall` it on the box at deploy.
- **The build of `CoordinatesConverter` is not pinned.** It ships no wheel, so pip builds it at install time with
  the newest `setuptools` on PyPI; the venv itself holds none.

**Changing a dependency** goes the other way: edit `requirements.txt` and `constraints.txt` together (pin the
version you tested), let CI pass, merge, deploy (the install above picks the pin up), then refresh from the box
to record what pip actually installed alongside it.

#237 installs `streetlevel` with `--no-deps` and lists the requirements it imports in `requirements.txt`, which
drops `torch`, `triton`, `pyequilib` and the `nvidia-*`/`cuda-*` wheels that no production module imports. A fresh
install measured 65 distributions and 4,963 MB of venv before and 24 and 291-294 MB after
([the report](../reports/2026-11-15-streetlevel-no-deps.md)).

**`constraints-ci.txt`** pins what the gated CI job installs and the box does not: the pytest runner and the
CPU-only torch `tests/test_torch_geometry.py` needs, at the versions CI ran before #237. It is not a freeze and
does not come from the box; bump a pin there by PR when the weekly `tests-latest.yml` run shows a newer version
passing.

### Rebuilding the venv

`.venv` is a symlink to the directory that holds the venv (`.venv-237` on the current host). A venv cannot be
renamed, because its scripts carry the absolute path of the interpreter they were built with, and
`python3 -m venv .venv` fails through the link. So build a new one **beside** it, in the daytime
(`python3 -m venv .venv-<date>`), run the two install lines and the checks from [Deploying](#deploying) against
it (`.venv-<date>/bin/` where they say `.venv/bin/`), and repoint the link in one atomic step:
`ln -sfn .venv-<date> .venv.new && mv -T .venv.new .venv`. The old
directory is untouched, so rolling back is repointing the link at it the same way. Remove it after a few clean
nights, by its full name and never a glob: `rm -rf .venv*` would take the serving venv and the link with it.

### The store marker

The queue refuses to scrape a store root that does not carry the file **`<store-root>/.pano-store`** (#161).
Before it, an sshfs mount that had dropped left an ordinary local directory at `/mnt/panostore`, and the
queue created the store root there, every city found no ledgers, re-downloaded its corpus onto the 30 GiB
root disk and exited 0 — the files hidden again once the mount came back. The marker lives **on the remote
store**, so it survives remounts and is absent from the empty directory under the mount point.

- **Missing at startup:** the queue prints one line on stderr naming the path and exits **5** having run
  nothing and written nothing — not the store root, not `scrape_queue.log`, not the lock. `cron_notify`
  passes 5 through, so the night's message says `exit 5`.
- **Missing before a city starts** (the check repeats before every city, in every pass — sshfs can drop at
  02:00): that city is booked `store_missing` and never started. The summary gathers them into one
  `STORE_MISSING (store not mounted; not started): …` line, the totals line says `N not started (store not
  mounted)`, and the night exits 1. The check is per city, so if the mount returns, later cities run.
- `--dry-run` prints a `WARNING` when the marker is missing and keeps its exit code.
- `DownloadRunner` does not check the marker: a hand run into an arbitrary directory is a documented use.

`chown root:root` + `chmod 555` on the underlying mount point
([downloader.md](downloader.md#if-the-pano-store-is-on-another-host)) stays as defence in depth.

**Creating it** (once per store root, and once for any new store root or host):

1. With the store mounted — `findmnt /mnt/panostore` shows `fuse.sshfs` — and as the cron user:
   `printf 'Project Sidewalk pano store; see docs/ops.md#the-store-marker\n' > /mnt/panostore/.pano-store`
2. Prove the directory *under* the mount is unmarked, without unmounting:
   `sudo mkdir -p /tmp/under && sudo mount --bind / /tmp/under && ls -la /tmp/under/mnt/panostore` must be
   empty. Remove a stray `.pano-store` there; if an earlier unmounted scrape left city directories or
   ledgers there, move them aside (e.g. to `/var/tmp/under-panostore-<date>/`) rather than deleting them,
   since they may be the only copy of that night's downloads. Before the next step, confirm the mount is
   made by root — `systemctl cat mnt-panostore.mount` shows a system unit with no `User=` — because a
   user-mode `fusermount` needs write access to the mount point, and after the `chmod 555` a refused remount
   would exit 5 every night. While it is bound,
   `sudo chown root:root /tmp/under/mnt/panostore && sudo chmod 555 /tmp/under/mnt/panostore`; then
   `sudo umount /tmp/under`. Record the date in the private runbook.
3. `.venv/bin/python scrape_queue.py --cities /etc/sidewalk/cities.csv --store-root /mnt/panostore --dry-run`
   prints no marker `WARNING` (and no `streetlevel is not importable` one).
4. Optional proof of the alarm: a throwaway crontab line (same crontab, so it inherits `SHELL`/`BASH_ENV`)
   running the queue under `cron_notify` with `--store-root /tmp/no-marker --only <city>` exits 5 before
   running anything, a `…: exit 5 on <host>` message arrives, and `cron_notify_probe.log` says `published`.
   Delete the line.

**The morning after:** `exit 5` in `~/cron_notify.log` means the store was not mounted at 19:00
(`systemctl status mnt-panostore.mount`, restart it, check the marker); a `STORE_MISSING` line means the mount
dropped mid-night.

### Folder permissions on the store

The scraper never chmods a folder, because on the store a chmod from its account clears setgid. New folders
are group-writable only because the store's folders carry a default ACL giving the group `rwx`; without it
the server's umask applies and new folders come out without group write.

### Rolling back, smallest blast radius first

1. **Stop the depth backfill:** add `--skip-depth` after the `--` in the cron line. Images are unaffected.
2. **Take one city out for a night:** prefix its manifest row with `#`.
3. **Re-run one city through the queue's own machinery** (lock, budgets, summary):
   `scrape_queue.py --cities … --store-root … --only <city_id> -- --all-panos`.
4. **Reinstall an earlier crontab** from the dated backups in the user's home (`crontab <file>`). Take a new
   backup first; one of the old ones still carries a secret and is mode 600 for that reason. A backup taken
   before the [heartbeat](#hearing-about-a-night-that-never-ran) went in has no heartbeat tail, so reinstalling
   it means the heartbeat alarm fires about 36 hours later. Add the tail back, or silence the alarm as in lever 5.
5. **Stop everything:** `crontab -r` after backing up — and if a queue is running,
   `pkill -TERM -f '^\S+/python \S+/scrape_queue\.py'` as well, because removing the crontab only cancels future
   starts. SIGTERM is the right signal: the queue translates it into an orderly exit that stops the city it is
   supervising, which in turn writes its `log.csv` row, and releases the lock. The pattern is anchored so it
   matches the queue process and **not** the [`cron_notify.py`](#hearing-about-a-bad-night) wrapper around it,
   whose own argv also contains `scrape_queue.py`: the wrapper forwards a SIGTERM it receives to the queue, so a
   bare `pkill -f scrape_queue.py` would deliver two, and the second lands while the queue is stopping its city.
   The queue then kills the city outright rather than orphaning it (#161), but the kill costs that city's
   `log.csv` row, which the first SIGTERM would have written. The store is untouched by any of this.
   **The [heartbeat alarm](#hearing-about-a-night-that-never-ran) fires about 36 hours after `crontab -r`.**
   That is correct, because nothing is running. For a deliberate stop, silence it from an admin shell with
   `aws cloudwatch disable-alarm-actions --region us-west-2 --alarm-names pano-scraper-heartbeat`. When the
   crontab is back, run `enable-alarm-actions` with the same arguments.

### Adding a city

1. Append `city_id,fqdn` to the manifest. Both halves come from
   `https://<fqdn>/v3/api/cities?utm_source=team`: the `city_id` must be the app's own id (it reads its crops
   from `<store-root>/<city_id>`, so any other name scrapes into a directory it never looks at), and the fqdn
   cannot be derived from the id. Check `https://<fqdn>/adminapi/panos` answers first.
2. `scrape_queue.py … --dry-run` takes no lock, shows the city in the plan while the queue runs, and
   [cross-checks the manifest](downloader.md#the-manifest-is-cross-checked-against-the-fleet) — any city
   still missing a row, or listed under the wrong id, is named and the dry run exits 1. A private deployment
   that is deliberately not scraped here gets a `#city_id,fqdn` row instead, once.
3. Add the same `city_id` to `log_analyzer/cities.csv`, or the analyzer never looks at it — and `CropRunner.py`
   refuses `--city` for it (exit 2), since that roster is what it checks the name of a crop store against
   ([#159](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/159)). A `#` row there means
   two things at once: the analyzer stops monitoring the city, **and** `CropRunner` stops accepting it. So
   do not comment a city out of `cities.csv` to quiet the analyzer if its crops are still wanted.
4. Nothing else: `DownloadRunner` creates `<store-root>/<city_id>` on its first run. A city whose folder was
   [pre-fetched before it had a server](downloader.md#pre-fetching-a-city-that-has-no-server-yet) already has
   ledger history, so its nights fail as `pano-list-empty` until the deployment serves panos.

### Hearing about a bad night

The queue's nonzero exit is the alarm, and every doc in this repo used to say "cron mails it". **The production
host cannot send mail** — it has no MTA, and from the day it was built (2026-09-01) until the wrapper below went
in (#141), `syslog` recorded `No MTA installed, discarding output` after every nightly while nothing else raised a
flag. So the crontab line runs the queue through `cron_notify.py`, which is cron's own rule with the delivery made
pluggable:

```
cron_notify.py --name scrape-queue --only-on-failure --log /home/ubuntu/cron_notify.log \
    --sink 'aws sns publish --region us-west-2 --topic-arn <arn> --subject "$NOTIFY_SUBJECT" --message file://$NOTIFY_BODY_FILE' \
    -- <the queue command>
```

- **The wrapper runs the command, streams its stdout+stderr through, and when it exits hands the whole capture
  to `--sink`.** Its default is cron's rule — deliver whenever there was any output, which is what lets a
  `WARNING` on an otherwise clean night reach anyone — and production passes `--only-on-failure` instead
  (decided 2026-09-18): **a message on a bad night, silence on a good one**. The subject is
  `scrape-queue: exit N on <host>`, the body is the queue's output, and a failure that printed nothing is
  still delivered with a body saying so. The cost is that a `WARNING` on a night that exited 0 is not mailed;
  it is still in that city's `scrape.log`. That cost is why every shape the runner itself calls a failure —
  a refused or stood-down depth phase, a missing Mapillary token, an empty pano list — is now a
  [condition](downloader.md#a-city-can-finish-ok-and-still-fail-the-night) that makes the night exit 1
  (#161). The summary carries **one line per condition kind**, naming the first city and listing the rest, so
  a refusal followed by 40 stood-down cities is two lines:

  ```
  [queue] depth-refused: Google refused the depth phase; latch written - 1 city, first chicago-il: HTTP 429 ...
  [queue] depth-stood-down: depth stood down on the block latch - 40 cities, first columbus-oh: latch set 0.2h ago (...); also ...
  [queue] 53/53 cities ok, 0 failed, 0 timed out, 0 not reached, conditions: depth-refused, depth-stood-down; 610.2 min total
  ```

  The first night after this lands may surface a long-standing silent condition; that is intended. The sink gets the body on stdin and in the file `$NOTIFY_BODY_FILE`
  names (`aws` reads it with `file://`, which sidesteps the 128 KB single-argument limit a `"$(cat)"` would
  hit), plus `$NOTIFY_SUBJECT` and `$NOTIFY_EXIT`.
- **Delivery is SNS, published with the instance role** — no credential on the box, no mail-service
  onboarding; an email subscription on the topic does the rest. The topic ARN, the role policy and who
  subscribes are in the private runbook. Nothing in this repo knows what the sink is; a host with a working
  MTA could pass `--sink 'mail -s "$NOTIFY_SUBJECT" ops@example.org'` instead.
- **The exit code is the queue's own.** The one code the wrapper adds is **4**: the queue exited 0 and the sink
  failed. A queue exit 1 plus a sink failure stays 1. Either way the wrapper prints `cron_notify: sink failed
  ...` on stderr — which cron discards on this host, which is what `--log` is for: one line per run, `<stamp
  with offset> exit <code> published <n> bytes` / `nothing to publish` / `sink failed (exit N)`. **A failed
  publish is only visible there**, so `tail -1 ~/cron_notify.log` is part of the morning check below. A
  queue that cannot be *started* (a moved interpreter, a bad path after a deploy) is reported *through* the
  sink with exit 127, since that is precisely the night nobody would otherwise hear about.
- **The message is the alarm, not the record.** SNS caps a message at 256 KB and a backlog night prints one
  line per pano, so the wrapper cuts the capture to `--max-bytes` (200 000 by default), keeping the head and
  most of the tail — the queue's summary is at the end — with a `[cron_notify] N bytes omitted` line between
  them. The full narrative is always `<store-root>/scrape_queue.log` (one `ok`/`failed`/`timed_out` line per
  city per pass, and one `not reached` line naming the cities a truncated night skipped) and each city's
  `scrape.log`; the [log analyzer](log-analyzer.md) encodes the checks a reader would otherwise make by hand.
- **Stopping the queue by hand: signal the queue, not the wrapper** — the anchored `pkill` in
  [rollback lever 5](#rolling-back-smallest-blast-radius-first) — because the wrapper forwards a SIGTERM it
  receives to the queue exactly once, so signalling both delivers two.

**Verify any change to this the way `BASH_ENV` was:** a throwaway line in the same crontab (so it inherits
`SHELL` and `BASH_ENV`), one minute out, with the sink copied from the nightly line:

```cron
<M> <H> * * *  /srv/sidewalk-panorama-tools/.venv/bin/python /srv/sidewalk-panorama-tools/cron_notify.py --name probe --only-on-failure --log /home/ubuntu/cron_notify_probe.log --sink '<the same sink>' -- false
```

A message with `probe: exit 1` in the subject arrives and `tail -1 ~/cron_notify_probe.log` says
`published`; delete the line. **`--only-on-failure` is not optional in the probe.** Without it the wrapper
is under cron's rule — deliver when the command *printed* something — and `false` prints nothing, so the sink
is never called and no message can arrive *whether or not the channel works*: the probe fails every time and
points at the delivery, while the log says `nothing to publish`. The first recipe here omitted it, and on
2026-09-19 the probe was run that way twice and the channel suspected before anyone read the decision in
`main()`. `--log` is there so a probe whose publish fails still leaves `sink failed` (or `sink could not
start`) somewhere; stderr under cron goes to the same nowhere this section is about. It is a file of its own
because the log line carries no job name: in `~/cron_notify.log` a probe's `exit 1 published` would read as
a failed night, and would be the `tail -1` [the morning check](#the-morning-after-a-deploy) reads. Record the
date it was proven in the private runbook; a channel nobody has seen deliver is the one this section exists
because of.

### Hearing about a night that never ran

`cron_notify` can only report a process that ran. If the box is stopped, cron is dead or the crontab was wiped
([rollback lever 5](#rolling-back-smallest-blast-radius-first) is `crontab -r`), nothing runs and nothing is
sent, which is the same silence as a clean night
([#167](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/167)). The dead-man switch is a
**heartbeat metric** that the box publishes to CloudWatch when the wrapper finishes, plus a CloudWatch alarm that
fires when no heartbeat has arrived for 36 hours. The alarm treats missing data as breaching and notifies the
same SNS topic as `cron_notify`.

- **The heartbeat means "the wrapper ran", not "the night passed".** It is published after the wrapper exits,
  whatever the exit code, because a bad night already has its own channel. A night that exits 1 sends two
  signals: `cron_notify`'s message, and the heartbeat as usual. The alarm never fires on a bad night that ran.
- **It is a crontab composition, not code.** The heartbeat is appended to the existing line after a `;`, so it
  runs whatever the queue's exit code. Nothing in this repo knows about it. A `--heartbeat` option on
  `cron_notify` was considered and not built. The heartbeat's only failure mode is that no datapoint arrives,
  and missing data is exactly what the alarm is built to catch, so a broken heartbeat (a missing IAM
  permission, a moved `aws` binary) cannot fail silently. It shows up as the alarm, and `~/heartbeat.log` says
  which of the two it was.
- **It is withheld unless `cron_notify` just wrote its log line.** A failure of the *queue* is reported by
  `cron_notify`. A failure of `cron_notify` itself is reported by nothing else: the venv's interpreter is gone
  (an OS upgrade removed the Python the venv links to), `cron_notify.py` fails to import after a bad pull, or
  the wrapper dies before it finishes. Cron's own mail is discarded on this host, so an ungated heartbeat would
  report those nights as healthy. `cron_notify` appends its `--log` line on every path it returns by, including
  exit 127 when the queue cannot start. So the tail publishes only if `~/cron_notify.log` was modified in the
  last 10 minutes; otherwise it writes `heartbeat withheld` and the alarm fires. The heartbeat therefore means
  "the wrapper ran to the end". It can no longer say a night ran when the wrapper was what broke.
- **Why 36 hours, as 36 one-hour periods.** The queue starts at 19:00 Pacific and ends when its 690-minute
  window closes or when every city is done, whichever is first. So the heartbeat lands anywhere from about
  19:00 (a night the queue refused at once: no store marker, or the lock still held) to about 06:45 the next
  morning. Two consecutive heartbeats can therefore be more than 24 hours apart, and a
  24-hour window would raise a false alarm after any early night followed by a full one. 36 hours means one
  missed night is reported by the following afternoon or evening. Hourly periods, not one daily period, so the
  window slides instead of snapping to UTC midnight. CloudWatch allows up to seven days of evaluation range when
  the period is one hour or longer. **36 hours is a lower bound.** When real datapoints are fewer than the
  evaluation periods, CloudWatch evaluates over a somewhat wider range and keeps the last real datapoint in it,
  and AWS does not publish that width. So the alarm fires a little after 36 hours. Record the real lag the first
  time it fires. The extra time only adds margin against false alarms.
- **Cost:** one custom metric and one standard alarm, well under a dollar a month.

**1. Instance role permission.** Add this statement to the box's instance-role policy, the one that already
allows `sns:Publish` to the topic. `PutMetricData` has no resource-level permissions, so `Resource` must be `*`.
The namespace condition is what limits it:

```json
{
  "Sid": "PanoScraperHeartbeat",
  "Effect": "Allow",
  "Action": "cloudwatch:PutMetricData",
  "Resource": "*",
  "Condition": {
    "StringEquals": { "cloudwatch:namespace": "SidewalkPanoramaTools" }
  }
}
```

**2. One datapoint by hand, before the alarm exists.** As the cron user on the box, run the publish:

```bash
aws cloudwatch put-metric-data --region us-west-2 --namespace SidewalkPanoramaTools --metric-name QueueHeartbeat --value 1 --unit Count
```

It prints nothing and exits 0. `AccessDenied` means step 1 is missing or names a different namespace. Publish
before creating the alarm: an alarm with missing data treated as breaching and no datapoint at all goes
straight to **ALARM** and sends an ALARM message within minutes of being created. With this datapoint in place,
its first evaluation goes to OK.

**3. The alarm.** Create it from an admin shell, not from the box, because the role above cannot create
alarms. `<ACCOUNT_ID>` is the account that owns `pano-scraper-alerts`:

```bash
aws cloudwatch put-metric-alarm --region us-west-2 \
  --alarm-name pano-scraper-heartbeat \
  --alarm-description "No nightly scrape_queue heartbeat for 36 h: box stopped, cron dead, or crontab wiped. See docs/ops.md, Hearing about a night that never ran." \
  --namespace SidewalkPanoramaTools --metric-name QueueHeartbeat \
  --statistic Sum --period 3600 \
  --evaluation-periods 36 --datapoints-to-alarm 36 \
  --threshold 1 --comparison-operator LessThanThreshold \
  --treat-missing-data breaching \
  --alarm-actions arn:aws:sns:us-west-2:<ACCOUNT_ID>:pano-scraper-alerts \
  --ok-actions arn:aws:sns:us-west-2:<ACCOUNT_ID>:pano-scraper-alerts
```

`--ok-actions` sends one message when the alarm recovers. It fires only on a transition, never nightly. There is
no `--dimensions` on either side and no `--unit` on the alarm; AWS recommends omitting the unit there. A metric
alarm compares dimensions exactly, so adding one to the publish later means adding it here too.

**Check the topic's encryption first:** `aws sns get-topic-attributes --region us-west-2 --topic-arn
arn:aws:sns:us-west-2:<ACCOUNT_ID>:pano-scraper-alerts --query Attributes.KmsMasterKeyId`.
- `null`: the topic is unencrypted, and there is nothing to do.
- `alias/aws/sns`: CloudWatch cannot publish to a topic under the AWS-managed key. Switch it to a customer-managed key.
- A customer-managed key: its key policy needs a statement letting CloudWatch use it, for example:

```json
{
  "Sid": "AllowCloudWatchAlarmsToPublish",
  "Effect": "Allow",
  "Principal": { "Service": "cloudwatch.amazonaws.com" },
  "Action": ["kms:Decrypt", "kms:GenerateDataKey"],
  "Resource": "*"
}
```

**4. The crontab.** Append this to the **end** of the existing nightly line, on the same line (cron has no line
continuation; the backslashes in [Nightly deployment](downloader.md#nightly-deployment) are only for display):

```
 ; if [ -n "$(find /home/ubuntu/cron_notify.log -mmin -10 2>/dev/null)" ]; then aws cloudwatch put-metric-data --region us-west-2 --namespace SidewalkPanoramaTools --metric-name QueueHeartbeat --value 1 --unit Count >> /home/ubuntu/heartbeat.log 2>&1 && echo "$(date -Is) heartbeat published" >> /home/ubuntu/heartbeat.log || echo "$(date -Is) heartbeat FAILED" >> /home/ubuntu/heartbeat.log; else echo "$(date -Is) heartbeat withheld: cron_notify.log not written" >> /home/ubuntu/heartbeat.log; fi
```

Bash reads this as `<wrapper> ; if <log fresh>; then ((put && echo published) || echo FAILED); else echo
withheld; fi`. The 10 minutes is the gap between the wrapper's last write and this check, which is seconds.
`find ... -mmin -10` prints the path only when the file exists and is that fresh, and `2>/dev/null` keeps a
missing log quiet. A missing log counts as not written. This was checked under bash, with a stub `aws` and stub
wrappers on both paths. A wrapper that writes its line and exits 0, 1, 3, 5 or 127 publishes. A missing
interpreter (with a stale or absent log), a wrapper that exits without its line, and a wrapper killed by
SIGKILL are each withheld, and `aws` is not called. `date -Is` is used rather than a
`date +%...` format because cron turns an unescaped `%` into a newline. `aws` is found the same way the sink
finds it, since both run under the same crontab's environment. Back up the crontab first (`crontab -l >
~/crontab.<date>`), as for any crontab edit.

**5. Testing it.** Each step proves one link:

1. *Permission:* step 2's manual publish exited 0.
2. *Alarm wiring:* `aws cloudwatch describe-alarms --region us-west-2 --alarm-names pano-scraper-heartbeat
   --query 'MetricAlarms[0].StateValue'` turns `OK` within a few minutes of creation, and the OK action
   delivers one message. If it goes to `ALARM` despite the manual datapoint, the alarm's namespace, metric
   name or dimensions do not match the publish. With missing data treated as breaching, a metric the alarm
   never sees reads as `ALARM`, not `INSUFFICIENT_DATA`. If more than 36 hours passed between step 2 and
   creating the alarm, publish again first.
3. *Delivery:* `aws cloudwatch set-alarm-state --region us-west-2 --alarm-name pano-scraper-heartbeat
   --state-value ALARM --state-reason "delivery test"`. An ALARM message arrives. The next evaluation puts it
   back to `OK` (a second message), because real data is present.
4. *The crontab:* the morning after the first night, `tail -1 ~/heartbeat.log` says `heartbeat published` with
   that morning's date, and the alarm is `OK`.

Steps 1 to 3 do not prove that a real missed night fires the alarm. That would take 36 hours of no scraping.
`set-alarm-state` proves the notification path, and `--treat-missing-data breaching` with no data is what
CloudWatch documents. Record the date it was proven in the private runbook.

**When it fires:** `ssh` to the box. If it does not answer, the box is down. Otherwise check `systemctl status
cron`, then `crontab -l` (is the line still there, with its tail?), then `tail ~/cron_notify.log` (did the
wrapper run?), then `tail ~/heartbeat.log`:
- **`FAILED`**, with last night's line in `cron_notify.log`: the queue ran and only the publish broke. The `aws`
  error is in the same file.
- **`withheld`**, with a stale `cron_notify.log`: cron ran the line but the wrapper never finished. Run the
  wrapper's command by hand to see why (a missing interpreter, an import error after a pull).
- **No line for last night at all:** cron never ran the line (cron stopped, the crontab gone, or the box down
  over 19:00).

### The morning after a deploy

- No message arrived — and `tail -1 ~/cron_notify.log` carries last night's date and says
  `nothing to publish (clean run, --only-on-failure)`. The message is failure-only, so silence is ambiguous
  on its own: it is a quiet night *or* a wrapper that never ran, and the log line is what tells them apart.
  A night that never ran at all is also caught off the box, by the [heartbeat
  alarm](#hearing-about-a-night-that-never-ran), but only after 36 hours, so the log line is still the
  morning's check.
- `scrape_queue.log`: every city `ok (exit 0)`, and `pass 2 starting` if any ran out of budget.
- `scrape_queue.log` ends with `manifest checked against N public and M private cities (roster from …)`, and
  `grep ERROR scrape_queue.log` prints nothing — a `cities missing from the manifest` or
  `manifest not cross-checked` line is the night's failure
  ([the cross-check](downloader.md#the-manifest-is-cross-checked-against-the-fleet)), whether or not the mail
  arrived. So is a line naming a condition code (`depth-refused: …`, `mapillary-token-missing: …`) —
  [the codes table](downloader.md#a-city-can-finish-ok-and-still-fail-the-night) says what each means.
- `tail -1 <city>/log.csv` has 20 fields (once [#182](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/182) is deployed; 19 from 2026-09-17 until then); blanks mean a phase never finished.
- `grep -h "backing off" */scrape.log | grep -E "\((HTTP [0-9]+|[0-9]+ retries were needed)\)"` prints nothing —
  a push-back from Google would be the first sign the pacer's persisted standing is too aggressive. The reason
  in parentheses matters: `(network failure)` and `(unexpected failure)` are the loop's own arms, one timeout
  anywhere in 52 cities writes one, and neither touches the persisted standing. `Google is refusing requests` in
  any `scrape.log` is the stand-down itself. That grep is the **depth** phase's pacer only; the image phase
  has its own line below.
- `grep -hE "Failed to download pano \S+ \((HTTP [0-9]+|interstitial)\)" */scrape.log` prints nothing — a
  line there is Google refusing a tile or a zoom probe
  ([When Google pushes back](#when-google-pushes-back-on-the-image-phase)). `Backing off _fetch_tile` lines no
  longer appear at all since #162 (`backoff` logs nothing now); historical ones in rotated logs are the
  evidence of how often tiles were refused before.
- `grep -ls "over the viewer ceiling" */scrape.log* */refetch.log*` prints nothing. A hit is [the width
  tripwire](#the-width-tripwire): a source now serves panoramas wider than 8192-class GPUs can render. It never
  fails a night and is never mailed on a clean one, so this grep is the only place it surfaces — and it runs
  only when someone runs it, here or under [routine checks](#routine-checks). A hit may be old — a line persists until rotation ages it out, so `grep -h` it to read the timestamps.
- The analyzer's fleet block, for the checks it encodes.

### Routine checks

The alarm carries only a nonzero exit, so some things that matter never reach anyone on a night that exits 0.
**Nothing runs these, and no schedule is set for them** — they are what to look at whenever someone looks at
the fleet, beyond the analyzer:

- `grep -ls "over the viewer ceiling" */scrape.log* */refetch.log*` prints nothing. A hit is [the width
  tripwire](#the-width-tripwire); it is never mailed on a clean night, so this grep is the only place it
  surfaces. A hit may be old — a line persists until rotation ages it out, so `grep -h` it to read the timestamps.
- Raised image attempts per city, and their mean duration, the measurement
  [#178](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/178) sizes `images-no-success` from:
  `grep -hE "Failed to download pano .*\(after [0-9.]+ s\)$" */scrape.log | sed -E 's/.*\(after ([0-9.]+) s\)$/\1/' | awk '{n++; t+=$1} END {print n, (n ? t/n : "n/a")}'`
  for the fleet, or one city's `scrape.log` at a time. Each raise's ERROR line ends `(after S s)`, the attempt's
  own duration, from the deploy of [#229](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/229) on;
  lines written before that deploy carry none and are left out of the mean, never read as 0. After it, a frame
  disagreement's line is the one raise-shaped line with no suffix, because it is an answer, not a raise; before it,
  no line has one, so a missing suffix there says nothing.
- `tail -1 ~/cron_notify.log` carries last night's date. A failed publish is visible
  [only there](#hearing-about-a-bad-night).
- `tail -1 ~/heartbeat.log` says `heartbeat published` with last night's date. A failed heartbeat
  [raises the alarm](#hearing-about-a-night-that-never-ran) eventually, but this file says so first.
