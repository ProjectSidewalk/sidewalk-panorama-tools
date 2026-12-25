# Truncated panoramas on the store: a post-mortem (#274)

**Date:** 2026-12-21. **Issue:** [#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274).
**Data:** [`data/2026-12-21-truncated-panos.json`](data/2026-12-21-truncated-panos.json).
**Pinned by:** `tests/test_truncated_panos_report.py` (every number below: the counts from the artifact, the seam
figures measured on `samples/sample_pano.jpg`), `tests/test_gsv_photometa_zoom.py`
(`test_a_13312_frame_of_a_16384_pano_through_the_image_phase_leaves_no_corner_on_the_store`) and
`tests/test_black_bands.py` (`TestTheSeamMeasurement`).

## The question

Some files on the pano store are 13312×6656 JPEGs of panos that are recorded, and served by Google, at
16384×8192. Each one is the top-left 26×13 tiles of the 32×16 zoom-5 grid: 81% of each axis, 66% of the
picture, and its seam does not close. Downstream consumers found them (the auto-labeler's census,
sidewalk-validator-ai#144), not this repo. How many are there, can they be repaired, and why did nothing here
notice for years?

## What happened

1. **Cause: the downloader's own default frame.** By 2020-05 (`b131e6f`, the last change to the downloader
   before the first candidate; the per-host default itself is older) the GSV downloader stitched every pano at
   a 13312×6656 default, or 16384×8192 when the host was Seattle's (`sidewalk-sea.cs.washington.edu`).
   Where that default came from changed, by date on master:
   - until 2021-03, it was overridden by the size in Google's own `cbk?output=xml` metadata, and kept
     whenever that read failed;
   - for about two weeks in 2021-03, it was read from a hand-exported app metadata CSV;
   - from 2021-03-19 (`887f926`, "Restored correct image size defaults") to 2022-03-22 (`f5638ec`), the
     default was the frame, with no lookup: every non-Seattle pano was stitched at 13312×6656.

   A 16384×8192 pano stitched on that 26×13 grid is its top-left corner. The stitcher fetched those tiles,
   found nothing wrong with any of them, and saved a valid, complete JPEG at exactly the size it had asked for.
   The app's own record was not the cause on master outside that two-week CSV: the downloader first read
   `/adminapi/panos` on 2022-03-22, a week after SidewalkWebpage evolution 135 (commit `40e29a9`, 2022-03-14,
   "nullifies incorrect pano metadata") set every recorded width to NULL. That evolution's down-migration
   writes 13312×6656 back into every row, which is the value it replaced.

   The store fits this. seattle-wa, the one host with a 16384 default, has 185699 records and no candidate.
   By mtime, 7211 of the dated candidates are from 2021-04 or later, inside the hardcoded era; 2001 are from
   before 2021-03, when Google's XML metadata or the fallback after a failed read set the frame (which of the
   two cannot be told now); 195 are from 2021-03 itself, which straddles the change. Two caveats: this is
   master on those dates, and which commit the production scraper ran in 2020-21 is not recorded anywhere in
   this repo; and an mtime is the write time only if no later copy reset it.
2. **Why it was silent.** Every check judged either the input (the frame it was given; did each tile
   arrive?) or the container (is the JPEG whole?). None judged the picture. A 13312×6656 file at the
   13312×6656 the downloader asked for is what success looked like. No tile was undersized, no pixel was
   black, and the ledger read `downloaded=1`, so nothing would ever look at the file again: the file on disk
   is the resume marker.
3. **Closed twice.** The path that wrote these files was replaced on 2022-03-22, when the frame started
   coming from the app's record. That path had the same blind spot (nothing compared the frame with what
   Google serves), so on 2026-09-26 the #74/#181 frame checks closed it for any frame source:
   `gsv.resolve_frame` asks photometa which levels Google serves and refuses a frame no level admits, and
   `frame_covers_pano` does the same on the probe arm. Both refuse before the fan-out, with
   `FrameDisagreementError`, unledgered.
4. **Found, 2026-12.** The census in sidewalk-validator-ai#144 compared stored headers against the records.
   `refetch_panos.py --recover-truncated` (#275) was built to repair what can be repaired.

## Method

A zero-request dry run of `refetch_panos.py --recover-truncated` over every city in the production manifest
(62 rows), from 2026-12-17 to 2026-12-19 on the production host. Each city's work-list was its own
`/adminapi/panos` GSV records (pano_id plus recorded width and height). A candidate (`would_fetch`) is a stored
file whose header is 13312×6656 and whose record is 16384×8192. This is a **sweep**, not a sample: the dry run
considered 1657409 records in all, found no file for 84601 of them (`absent`), and read 1572412 stored files.
pittsburgh-pa had been run live on 2026-12-17, so its candidates read `skipped_ledgered`: the dry run drops a
ledgered record before it opens any file, so those 396 were counted, not read. Its live ledger is the yield
measurement.

7 of the 62 cities had no GSV record to consider (bayonne-fr, evansdale-ia, juneau-ak, laurens-ia, niteroi-br,
richmond-va, rio-linda-ca), so their zero is vacuous: nothing of theirs was read. Why, from the project owner
(Jon Froehlich, 2026-12-21, relayed in the session that wrote this report): bayonne-fr, evansdale-ia,
juneau-ak, laurens-ia, richmond-va and rio-linda-ca take their imagery from Mapillary or Panoramax, not GSV,
and niteroi-br has no users yet. The artifact does not record it; it is his account, not a measurement.

**The raw outputs and the id lists are committed** under `data/2026-12-21-truncated-panos/`: every city's
dry-run stdout and the sweep's `fleet_dry.tsv`, verbatim, and per city with candidates an id list captured on
the production host on 2026-12-21 at zero requests (`pano_id,status,stored_mtime`): every id in the city's
`refetch_log.csv`, since the live run fetches only candidates, plus every id recorded 16384×8192 whose stored
header was still 13312×6656. `reports/scripts/truncated_panos.py` reduces them to the artifact (reading `fleet_dry.tsv` only to check
that it agrees with the per-city outputs), and the test asserts the committed artifact is exactly its output
and that each list holds one id per candidate the dry run counted.

The id lists are **a mid-run snapshot, not the labels of record.** columbus-oh's and cdmx's were captured while
the live run was going, and 3 columbus-oh files were swapped between the capture's last read of
`refetch_log.csv` and its stat: they came out with a blank status and a 2026-12-21 mtime. The reduction relabels
those 3 rows `recovered`, which is what `refetch_log.csv` said when they were checked, and a test holds every
row not marked recovered to an mtime of 2021-10 or earlier. A file's label is the final `refetch_log.csv`.
Both lists will be re-captured once the live run has finished, which need not hold this report.

**The 9803 rows are 9802 distinct ids.** One pano, `28IlhbgmzyrcaFGbjOETTw`, has a stored truncated file in
both cdmx and columbus-oh. It is not a two-city oddity: the same id is recorded and stored in six cities'
stores (cdmx, columbus-oh, newberg-or, pittsburgh-pa, seattle-wa and spgg), which points to one pano the app
serves everywhere rather than a street in any of them; why it does was not established. Anyone who
concatenates the lists should key on `(city, pano_id)` for files and expect one repeat in the ids.

## The numbers

| city | records considered | truncated (would_fetch) | stored between |
|---|---|---|---|
| cdmx | 48959 | 6187 | 2020-10 and 2021-08 |
| columbus-oh | 21969 | 3052 | 2020-07 and 2021-10 |
| spgg | 34707 | 168 | 2020-08 and 2021-03 |
| pittsburgh-pa | 19793 | 396 (run live 2026-12-17) | 2020-08 and 2021-02 (the 326 kept) |
| the other 58 cities | | 0 | |

9407 truncated files remain to try, 9803 with pittsburgh-pa. **Every dated candidate's mtime is 2021-10 or
earlier**: the 9407 of the three dry-run cities, dated by the dry run, and pittsburgh-pa's 326 that stay
truncated, stat-ed on 2026-12-21 (2020-08 and 2021-02). Its 70 recovered files carry their repair date and say
nothing about when the corner was written. That is the check #274 asked for: a newer file would have meant a writer path the frame checks
miss. cdmx's are bunched: 6129 of them in 2021-08.

**Recovery yield, pittsburgh-pa (live, all 396):**

| outcome | count | what it means |
|---|---|---|
| recovered | 70 | Google still serves the same picture; the whole pano replaced the corner |
| gone | 277 | retired at Google; the corner is the only copy there will ever be |
| mismatch | 49 | Google re-rendered it; the corner is kept, the stored picture is the one the labels were placed on |

So 70 of 396 (17.7%) came back whole, and the other 326 (82.3%) will stay truncated for good. That leaves
9733 still truncated after pittsburgh-pa. A live run over spgg, columbus-oh and cdmx started on the production
host at 2026-12-21 06:52 Pacific; its yield will be added here, and every file it recovers leaves the
truncated set.

## Lessons

1. **Check the output, not just the inputs.** The fault was in the writer, so no check on a record could
   have caught it, and a frame check on the input stops this cause but not the next one (another default, a
   new provider, a stitcher change). The property that was violated is one a pano has whatever produced it:
   a whole 360° equirectangular picture wraps, so its first and last columns are neighbours.
   `common.seam_mae` measures that from the pixels alone, and `scan_black_bands.py` now ledgers it for every
   stored pano (`seam_mae`), from the decode it already makes. On `samples/sample_pano.jpg`, a real
   13312×6656 stitch, through that same decode: the whole pano reads 4.96, and its top-left corner (81% of
   each axis, re-encoded at quality 90) 32.1. A full-height cut at each of the 25 interior tile boundaries
   reads no less than 16.95 (at tile 25, the one nearest the right edge). That is a margin, not a
   threshold: neighbouring columns inside the whole pano differ by a median of 3.6, 6.4 at the 95th
   percentile and up to 17.8, above that weakest cut, so one column pair is noisy. Whether one reduced
   column a side (`SEAM_COLUMNS = 1`) separates truncated from whole across the store is for the calibration
   to say.
2. **A defect in an archive gets more expensive every day it sits there.** The repair needs the picture
   Google still serves. Of pittsburgh-pa's 396, 82.3% stopped being served, or were re-rendered, while the
   file sat there. A check that had run in 2020 would have found them when all of them were still
   repairable.
3. **Pin the failure end to end, whatever its source.** The frame checks had unit tests at the `gsv` level.
   The new regression drives a 13312×6656 frame of a 16384×8192 pano through the image phase on all four
   arms and asserts the store holds no corner and no ledger row; with the refusal disabled it fails on all
   four. Today the frame enters through the record, so that is where the test feeds it, but the refusal
   compares the frame with what Google serves, so it holds for a frame from any source.

## Wrong turns

* The first fleet dry run was a foreground `aws ssm send-command` loop. It was killed at the command's
  execution timeout part-way through chicago-il on 2026-12-17. The re-run was a detached script that skips
  cities already done.
* The first draft of this report (PR #277 at `7e0b4a2`) gave the cause as a stale 13312 in `/adminapi/panos`,
  taken from an existing docs sentence. This repo's history says otherwise (above); review 1 on #277 caught it.
* The first id capture for columbus-oh came out 11 short. The live repair was running in that city, and 11
  panos were recovered between the capture's read of `refetch_log.csv` and its header scan: the header said
  16384 and the log, as read, did not list them. The capture now reads the log again after the scan and takes
  the union.

## Open questions

* **The seam threshold.** `seam_mae` is recorded and never cut on. The labelled set is now committed: the raw
  dry-run outputs and every truncated id under `data/2026-12-21-truncated-panos/` (a `pano_id` is Google's and
  globally unique, so a bare id list is safe). A read-only sweep of a sample of the affected cities ran on the
  production host on 2026-12-21; its calibration report sets the threshold, and only then should the GSV save
  note a `seam-open` run condition (a flag, never a refusal: the store is an archive).
* **Which code wrote them.** Only master's history is known; a deploy record from 2020-21 would settle it.
* **Crops cut from the 326 that stay truncated**, and from the recovered ones (whose crops were cut from the
  corner and are not refreshed): consumers skip them on the dims check (`dims_mismatch`), but re-cutting the
  recovered ones is a separate decision.
* **cdmx's 2021-08 cluster.** The month is inside the hardcoded era, so the cause is the same; why one month
  holds 6129 of cdmx's 6187 (one large scrape?) is not recorded.
