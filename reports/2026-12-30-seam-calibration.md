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

## Results, 2026-12-30 (after the entry above)

The draw took 10120 whole panos from 52 cities; 7 more cities have no GSV record with a width and height, and 2 gave
all they had (beringen-be 101, goiania-br 19). The sweep ran on the production host from 14:24 to 15:15 Pacific and
measured every one (`sweep.txt`). The pilot's own draw is `pilot_select.py` (fixed seed). One pilot pano, stored at
13312×6656 but recorded at 3328×1664, is neither whole nor truncated and is left out of the tables; it reads 2.37. The pilot's whole panos include 10 user
photospheres, which the sample leaves out; they read 4.24 at most.

| panos | n | min | median | 95th pct | 99th pct | max |
|---|---|---|---|---|---|---|
| sample, whole | 10120 | 0.46 | 2.20 | 6.23 | 8.34 | 12.91 |
| pilot, whole | 4579 | 0.56 | 2.18 | 5.98 | 8.57 | 12.52 |
| pilot, truncated | 886 | 12.82 | 42.81 | 74.21 | 94.27 | 124.46 |

What each limit would have done:

| limit | sample, whole flagged | pilot, whole flagged | pilot, truncated missed |
|---|---|---|---|
| 12.6 | 1 | 0 | 0 |
| 15 | 0 | 0 | 3 |
| 18 | 0 | 0 | 10 |
| 20 | 0 | 0 | 28 |
| 25 | 0 | 0 | 67 |
| 30 | 0 | 0 | 141 |

**The rule adopts 20.** No sampled pano is over it, so there was none to look at. The highest, 12.91, is also above
the pilot's lowest truncated pano (12.82): the two populations do overlap, and no limit separates them exactly.

## What this does and does not show

* **False flags.** Zero in 10120 puts the rate under 2.96 per 10,000 (one-sided 95%), in a sample that is equal per
  city, not weighted by downloads. December 2026 had 46295 GSV downloads by the 30th (`december_downloads.csv`, counted
  from the cities' image ledgers; the entry's 47,000 is all sources, 46899). If a month's mix behaved like the sample,
  the bound would still allow 14 false flags a month, so the count alone does not rule out an occasional false alarm.
  The gap does more: nothing in 14699 whole panos, sample and pilot together, comes within 7 of the limit.
* **Misses.** At 20 the flag misses 28 of the pilot's 886 truncated panos (3.2%). It is a check on a writer that
  breaks for many panos, not a detector to trust on one.
* **The sample is what the store holds,** so it speaks for a new city only as far as that city looks like these. All of the truncated panos are one cut, #274's 81%: another cut may
  leave edges that match more often.
* **15 would also have passed** on these panos. It was not the limit under test, and choosing it now would be picking
  it from this sample.
