# Truncated panoramas on the store: a post-mortem (#274)

**Date:** 2026-12-21. **Issue:** [#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274).
**Data:** [`data/2026-12-21-truncated-panos.json`](data/2026-12-21-truncated-panos.json).
**Pinned by:** `tests/test_truncated_panos_report.py` (every number below), `tests/test_gsv_photometa_zoom.py`
(`test_the_274_record_through_the_image_phase_leaves_no_corner_on_the_store`) and `tests/test_black_bands.py`
(`TestTheSeamMeasurement`).

## The question

Some files on the pano store are 13312×6656 JPEGs of panos that are recorded, and served by Google, at
16384×8192. Each one is the top-left 26×13 tiles of the 32×16 zoom-5 grid: 81% of each axis, 66% of the
picture, and its seam does not close. Downstream consumers found them (the auto-labeler's census,
sidewalk-validator-ai#144), not this repo. How many are there, can they be repaired, and why did nothing here
notice for years?

## What happened

1. **Cause.** Before the #74/#181 frame checks (2026-09-26), the GSV downloader sized its tile grid from the
   width in `/adminapi/panos`. Until SidewalkWebpage evolution 135 (2022-03) the app recorded 13312×6656 for
   every pano, so a pano that Google serves at 16384×8192 got a 26×13 grid. The stitcher fetched those tiles,
   found nothing wrong with any of them, and saved a valid, complete JPEG at exactly the recorded size.
2. **Why it was silent.** Every check judged either the input (is the record well-formed? did each tile
   arrive?) or the container (is the JPEG whole?). None judged the picture. A 13312×6656 file at the recorded
   13312×6656 is what success looked like. No tile was undersized, no pixel was black, and the ledger read
   `downloaded=1`, so nothing would ever look at the file again: the file on disk is the resume marker.
3. **Fixed going forward, 2026-09-26.** `gsv.resolve_frame` asks photometa which levels Google serves and
   refuses a frame no level admits, and `frame_covers_pano` does the same on the probe arm. Both refuse before
   the fan-out, with `FrameDisagreementError`, unledgered.
4. **Found, 2026-12.** The census in sidewalk-validator-ai#144 compared stored headers against the records.
   `refetch_panos.py --recover-truncated` (#275) was built to repair what can be repaired.

## Method

A zero-request dry run of `refetch_panos.py --recover-truncated` over every city in the production manifest
(62 rows), from 2026-12-17 to 2026-12-19 on the production host. Each city's work-list was its own
`/adminapi/panos` GSV records (pano_id plus recorded width and height). A candidate (`would_fetch`) is a stored
file whose header is 13312×6656 and whose record is 16384×8192. This is a **sweep**, not a sample: every
stored GSV pano of every listed city was read, 1657409 records in all. pittsburgh-pa had been run live on
2026-12-17, so its candidates read `skipped_ledgered`; its live ledger is the yield measurement.

## The numbers

| city | records considered | truncated (would_fetch) | stored between |
|---|---|---|---|
| cdmx | 48959 | 6187 | 2020-10 and 2021-08 |
| columbus-oh | 21969 | 3052 | 2020-07 and 2021-10 |
| spgg | 34707 | 168 | 2020-08 and 2021-03 |
| pittsburgh-pa | 19793 | 396 (run live 2026-12-17) | not recorded |
| the other 58 cities | | 0 | |

9407 truncated files remain to try, 9803 with pittsburgh-pa. **Every candidate's mtime is 2021-10 or
earlier.** That is the check #274 asked for: a newer file would have meant a writer path the frame checks
miss. cdmx's are bunched: 6129 of them in 2021-08.

**Recovery yield, pittsburgh-pa (live, all 396):**

| outcome | count | what it means |
|---|---|---|
| recovered | 70 | Google still serves the same picture; the whole pano replaced the corner |
| gone | 277 | retired at Google; the corner is the only copy there will ever be |
| mismatch | 49 | Google re-rendered it; the corner is kept, the stored picture is the one the labels were placed on |

So 70 of 396 (17.7%) came back whole, and the other 326 (82.3%) will stay truncated for good. A live run over
spgg, columbus-oh and cdmx started on the production host at 2026-12-21 06:52 Pacific; its yield will be added here.

## Lessons

1. **Check the output, not just the inputs.** A frame check on the record stops this cause. It cannot stop the
   next one (another stale field, a new provider, a stitcher change). The property that was violated is one a
   pano has whatever produced it: a whole 360° equirectangular picture wraps, so its first and last columns
   are neighbours. `common.seam_mae` measures that from the pixels alone. On `samples/sample_pano.jpg`, a real
   13312×6656 stitch, the whole pano reads 4.96 and its 81% corner 33.3, and a cut at any column reads no less
   than 16.2. `scan_black_bands.py` now ledgers it for every stored pano (`seam_mae`), from the decode it
   already makes.
2. **A defect in an archive gets more expensive every day it sits there.** The repair needs the picture
   Google still serves, and ~82% of these panos stopped being served, or were re-rendered, while the file sat
   there. A check that had run in 2020 would have found them when all of them were still repairable.
3. **Pin the historical scenario end to end, not only the unit that fixes it.** The frame checks had unit
   tests at the `gsv` level. The new regression drives the exact 2020 record through the image phase on all
   four arms and asserts the store holds no corner and no ledger row; with the refusal disabled it fails on all four.

## Wrong turns

* The first fleet dry run was a foreground `aws ssm send-command` loop. It was killed at the command's
  execution timeout part-way through chicago-il on 2026-12-17. The re-run was a detached script that skips
  cities already done.

## Open questions

* **The seam threshold.** `seam_mae` is recorded and never cut on. The 9803 known-truncated ids against the
  1.6 million others are a labelled set; a sweep of pittsburgh-pa, columbus-oh and spgg sets the threshold,
  and only then should the GSV save note a `seam-open` run condition (a flag, never a refusal: the store is an
  archive).
* **Crops cut from the 326 that stay truncated**, and from the recovered ones (whose crops were cut from the
  corner and are not refreshed): consumers skip them on the dims check (`dims_mismatch`), but re-cutting the
  recovered ones is a separate decision.
* **cdmx's 2021-08 cluster** is not explained beyond the general cause.
