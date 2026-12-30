# Calibrating the open-seam limit on the real pano store (#274)

**Date:** 2026-12-30. **Issue:** [#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274),
the first open question of the [truncated-pano post-mortem](2026-12-21-truncated-panos-postmortem.md).
**Data:** [`data/2026-12-30-seam-calibration.json`](data/2026-12-30-seam-calibration.json), reduced by
`reports/scripts/seam_calibration.py` from the files under `data/2026-12-30-seam-calibration/`.
**Pinned by:** `tests/test_seam_calibration_report.py`.

## The question

A whole equirectangular pano wraps: its first and last pixel columns are neighbours. A pano cut short on the
right does not, whatever cut it. `common.seam_mae` measures how far apart the two columns are, and the
post-mortem left it recorded and never cut on. Is there one limit that catches a truncated pano without failing
the night over a whole one?

## Decision entry, 2026-12-30 (written before the sample was drawn or measured)

What was known when this was written:

- **The pilot**, swept on the production host on 2026-12-21 with the unmodified `scan_black_bands.py`
  (`data/2026-12-30-seam-calibration/pilot.csv.gz`): in columbus-oh, pittsburgh-pa and spgg, every pano then in
  `refetch_log.csv`, 500 random panos recorded 13312×6656 and 1000 random others, less those with no file. The
  886 truncated ones read 12.82 to 124.46, the 4579 whole ones 0.56 to 12.52. The two nearly touch.
- 20 was picked by looking at the pilot, so the pilot's zero false flags at 20 are not evidence for 20.
- The store ledgered about 47,000 downloads in December 2026, and a false flag fails a night. Zero in 4579
  leaves room for a rate that would do that many times a month.

What is fixed here:

- **The limit under test is 20**, strictly over. It is above the pilot's best cut on purpose: a broken writer
  leaves many files, so missing the few truncated panos whose edges happen to match costs little, and a false
  flag costs a night.
- **The sample:** 200 whole GSV panos from each city with a #274 work-list outside the pilot's three (all of a
  city's, if it has fewer), from a seeded shuffle, drawn once by `seam_calibration.py frame`. Whole means the
  stored header is the recorded frame. User photospheres (`CAoS` ids) are out: they are not stitched here.
- **The rule.** Every sampled pano over 20 is looked at, and called `open` (the picture does not wrap: a correct
  flag, whatever its header says) or `closed` (it wraps: a false flag). No closed pano over 20: 20 is adopted.
  Any closed pano over 20: 20 is not adopted, and the choice goes to the project owner with the table of limits.
- **What it would switch on:** a `seam-open` run condition on GSV stitches, beside `edge-band`. The pano is
  saved and ledgered first; the flag never refuses one.

