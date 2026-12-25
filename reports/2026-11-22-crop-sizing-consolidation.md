# Consolidating the crop-sizing evidence: every rule on one gold, out of sample, and with the tilt term

2026-11-22. Part of [#186](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/186) (PR-A of its
plan; PR-B, the re-analysis of RampNet's tagger experiment, added section 5.11 on 2026-12-08). **Report-only: nothing in
`CropRunner.py`, no default, constant, flag or `crop_rule.json` key changes.** v2 stays the default, 5.8 m
stays, the flag keeps its name.

- Criteria, committed before any measurement: [`plans/2026-11-22-issue-186-crop-sizing-consolidation-plan.md`](plans/2026-11-22-issue-186-crop-sizing-consolidation-plan.md),
  commit `1ee6229`. The tilt arm's power simulation was committed next, on its own (`3370c1f`), and the
  study ran after it (`20d466e`). PR-B's criteria were committed on their own, before any figure by window
  stratum: [`plans/2026-12-08-issue-186-tagger-reanalysis-plan.md`](plans/2026-12-08-issue-186-tagger-reanalysis-plan.md),
  commit `578b27e`.
- Artifact: [`data/2026-11-22-crop-sizing-consolidation.json`](data/2026-11-22-crop-sizing-consolidation.json);
  inputs and per-ramp rows: [`data/2026-11-22-crop-sizing-consolidation/`](data/2026-11-22-crop-sizing-consolidation/);
  script: [`scripts/crop_sizing_consolidation.py`](scripts/crop_sizing_consolidation.py); tests:
  `tests/test_crop_sizing_consolidation_report.py`.

## Outcome

- **v3 and option A both beat v2** on all three discriminating metrics under criterion 2 (interval excludes 0,
  three of four cities agree), and the sign holds in all four leave-one-city-out folds. Two of those bars add
  less than they sound: every row that criterion 2 calls for one side has all four cities agreeing, so the
  three-of-four clause decided no verdict here; and on these scale-invariant metrics a held-out fold differs
  from the same city's in-sample difference by at most 0.0118, so "holds out of sample" is close to "all four
  cities agree" (section 5.3).
- **v3 against option A (D7):** v3 tracks the apron better on R² (all four cities, interval excludes 0);
  fill dispersion and p90/p10 are not distinguishable. The published "A is less dispersed" was a point
  estimate inside its own interval. R² here is a squared correlation, blind to the slope that fill log-sd
  sees, so "v3, narrowly" is the reading; the "high" criterion 7 gives it is by the letter of that criterion
  (section 7).
- **D2 (5.8 m against 6.0 m) is a choice of criterion**, as pre-stated: the two criteria's bootstrap
  ranges overlap and neither width is rejected by the other's.
- **D6:** both Mapillary cities (Richmond and Annapolis) need a wider v3 context than both GSV cities (São Paulo
  and Paterson) to reach the band centre, and Annapolis than Richmond. The bootstrap resamples panos inside
  these four fixed cities, so it carries no between-city variance and cannot say whether that is a provider,
  an imagery or a city effect: it is these two cities against those two. And **no held-out city misses the 45%
  floor** by the pre-stated rule, Annapolis included.
- **Tilt (#197's prerequisite):** for **v2**, criterion 6 reads **r.y better**: sizing at the rig-frame y
  tracks the hand-drawn apron better than sizing at the modelled gravity-frame y, against the plan's physical
  prior. For **v3** it reads **not distinguishable**, and the negated-pose control is also not distinguishable,
  so the pre-stated reading applies as written: *the gold cannot tell, the recommendation on #197's
  prerequisite is to keep sizing at the stored y on physical grounds, and under v3 the gold cannot see tilt at
  all.* Reading the undistinguishable control as support for r.y, and v3's same-signed differences as "the same
  direction", are arguments made after the result, not pre-stated; section 5.7 gives them labelled, with one
  post-hoc check that points the other way for v3.
- **Tagger (PR-B, question 2):** re-reading RampNet's fixed-FOV taggers by each rule's window, the one sentence
  the criteria fixed, *models trained at a fixed 90° score below fixed-25° models on the labels where v2 cuts
  70° or wider*, is **consistent with the data** for seed 86 (−0.1129 mAP [−0.1676, −0.0544], 304 test labels).
  The seed-87 pair does not agree (−0.0470 [−0.1151, +0.0166]), the 90° deficit is just as present where v2
  cuts narrow windows, and that cell has no leak-free check. It is evidence against fixed 90° crops for the
  tagger, not about where v2's wide windows hurt, and nothing here says what a model trained on rule-sized
  crops would score (section 5.11).

## 1. The question

Five decisions from PR #157 are parked on #186: D1 (flip the default to v3), D2 (5.8 m or 6.0 m), D3 (the flag
name), D6 (a per-city width for Annapolis) and D7 (v3 or option A). Both shipped constants were chosen and
scored on the same 658-apron gold, so every published comparison was in sample and without an interval, and
neither rule had been scored with the window sized where a tilt-corrected label actually sits. The issue
asks for the evidence from this repo, RampNet and the auto-labeler to be read as one body before anything
flips.

## 2. What was known before the criteria

The criteria file records it; in brief:

- **Public:** every v2, v3 and option A point estimate on this gold (the v2 and v3 artifacts). The planner
  re-ran the v3 study against RampNet `8d8d8ee` and got every block back (`pilot/v3-rerun-8d8d8ee.json`).
- **Seen in the planner's pilot** (`pilot/probe_tilt.py`): the modelled tilt shift, |dy| p50 0.79° / p90
  2.64° in São Paulo and 1.24° / 2.59° in Paterson, and the share of windows moving by more than 10% between
  g.y and r.y, 21% (v2) and 28% (v3) in São Paulo, 22% and 30% in Paterson.
- **Seen, and PR-B's:** the tagger's full-test mAPs and the planner's two-band split (`pilot/`). PR-B's
  criteria file lists what its engineer saw before writing them.
- **Seen by nobody:** any interval, any out-of-sample figure, any per-provider width, any metric under a tilt
  configuration. Those are this report's new content.

## 3. Evidence inventory

Status: **R** re-derivable offline from this repo today, **Q** quotable only, **M** raw input missing.

| # | Experiment | Objective it measures | Status here |
|---|---|---|---|
| E1 | Extent gold: RampNet `benchmark/<city>/boxes.json` + `records.jsonl` ([RampNet](https://github.com/ProjectSidewalk/RampNet)), 705 items, 658 boxed | One annotator's whole-apron boxes (box rule v2) | **R**, now copied: `gold.csv` |
| E2 | [Sizing v2](2026-08-19-crop-sizing-v2.md) | v1 against v2: fill, clearing, containment | **R**, reproduced below |
| E3 | [Sizing v3](2026-09-26-crop-sizing-v3.md), option A | v2, v3, option A: dispersion, R², the isotonic ceiling | **R**, reproduced below |
| E4 | RampNet [crop-window evaluation](https://github.com/ProjectSidewalk/RampNet/blob/main/docs/crop_window_eval.md), rounds 2-3 | Square v1-raw, v1-norm, geo-v1.5: containment, context ratio, a rule's scale-free spread | **R**: the four summaries are copied and reproduced below |
| E5 | The same, round 1 (`manual_labels`) | Near-point marks, not extents | **Q**; not gold |
| E6 | RampNet [tagger FOV experiment](https://github.com/ProjectSidewalk/RampNet/blob/main/docs/context_fov_86.md) | mAP of a tagger trained and tested at fixed FOVs | **R** from RampNet's logits, by each rule's window (section 5.11) |
| E7 | Three blind human rounds, sidewalk-auto-labeler `PLAN-crop-clarity.md` §5a | One judge's framing: the 0.49 threshold, the 0.28-0.44 band, ×2.5 | **Q**; the plan is now snapshotted here, the raw verdicts are **M** |
| E8 | [Consumer requirements](2026-08-09-cropper-consumer-requirements.md) | A survey of consumers' constants (the 10-15% band) | **Q** |
| E9 | [Clamp census](2026-08-09-clamp-census.md) | Depression percentiles of production labels by type | **R** (percentiles) |
| E10 | [Tilt study](2026-09-26-tilt-error-study.md) S3, S4 | Tilt shift against the window; PS labels on gold panos | **Q** |
| E11 | RampNet [crop cutter](https://github.com/ProjectSidewalk/RampNet/blob/main/docs/crop_cutter.md) | A gnomonic cutter against tagger crops | **Q** |
| E12 | v3-depth (#180, PR #211) | A depth-backed distance | **M** on the GSV gold (no depth artifact for a gold pano); equals v3 on Mapillary by construction (the `no_artifact` fallback) |
| E13 | Camera heights | Four different quantities (section 6.7) | **Q** |
| E14 | RampNet pano-tilt validation | Image-measured zenith against the record pose | **Q**, copied: `pano_tilt_validation_summary.json` |

E14 is what makes the tilt arm's model well posed: the zenith measured in the JPEG follows the record pose with
slopes 0.9708 (pitch) and 0.9782 (roll), MAE 0.2305°, on 434 accepted panos; Paterson 0.9724 / 0.9677 and São
Paulo 0.9932 / 1.005. So the gold's GSV JPEGs are rig-frame stitches the record poses describe, in
`pano_pose`'s sign. On the 70 gold panos themselves (added after the result, at review: 63 accepted and 7
declined by RampNet's estimator, all 70 fitted here), a least-squares line of image-measured on record pose has
slope 1.097 (pitch) and 0.991 (roll), r 0.944 and 0.972, and the mean absolute two-axis difference is 0.413°,
about half the modelled shift's p50 in São Paulo.

## 4. Method

**Inputs.** `extract` reads RampNet `8d8d8ee` and sidewalk-auto-labeler `2c46e7f` with `git show` (committed
blobs only) and writes `gold.csv` (705 rows, `status` kept, no attribution fields), RampNet's four
`crop_window_eval_<city>.json`, the pano-tilt validation summary and its rows for the 70 GSV gold panos, and a
snapshot of `PLAN-crop-clarity.md` with one absolute local path redacted; `provenance.json` pins each by
sha256. A `RAMPNET_ROOT`/`AUTO_LABELER_ROOT`-gated test rebuilds every file byte for byte. The gold is keyed
by `(city, pano_id, key)`; it carries no Project Sidewalk `label_id`.

**Rules.** Every 3:2 window is `CropRunner.compute_crop_box` over CropRunner's own sizing primitives, centred on
the gold point. v2 at ×2.5 (shipped), ×2.0, ×3.0; v3 at 5.8 m (shipped) and 6.0 m; option A at ×2.2 and ×2.5;
v1-norm (square) at ×1.0 and ×3.5; geo-v1.5 (square) at camera 2.5 m and 1.7 m.

**Metrics.** Discriminating: fill log-sd, fill p90/p10, R² of log window degrees on log apron degrees, and the
isotonic ceiling. Checks: clearing (fill at most 0.49) and positional containment. Percentiles are nearest
rank.

**Intervals.** Panos resampled within each city, 2000 replicates, the same replicates for every rule and
configuration, so every difference is paired; nearest-rank 2.5th and 97.5th percentiles.

**Out of sample, D6 and the tilt arm** follow the criteria file's operational definitions exactly: a constant
chosen on three cities and applied to the fourth; the per-provider v3 width at the band centre; and, on the
228 GSV ramps, the modelled stored point g = `gravity_pixel_from_rig_pixel(r, 0.95 × pose)`, with five
configurations: S-rig (centre r, sized at r.y), S-grav (centre r, sized at g.y), Off (centre g, sized at g.y),
S-neg (sized at the negated-pose point) and S-grav-noise (g.y plus 0.53° of click noise). Beta 1.0 and 0.88
are sensitivity rows.

The whole study runs in about 45 s from the committed extract (about 33 s before review 1's post-hoc checks
were added), so CI regenerates every block, intervals
included, and compares it with the artifact. PR-B's tagger blocks (section 5.11) are part of the same run; with
them the study took 90 s on the Windows box that ran PR-B, the tagger blocks alone 32 s.

## 5. Results

### 5.1 The new scorer is the old scorer

From `gold.csv` alone: the v2 artifact's eleven listed keys and the v3 artifact's thirteen, for both rules, in
every city and pooled, reproduce to a relative 1e-12 (R² and the isotonic ceilings to 1e-9); so do option A's matched scale (×2.2) and both selected widths (5.8 m matched to v2's pooled fill
p50 of 0.371, 6.0 m at the band centre). RampNet's square rules reproduce its committed detection-mode
summaries and its v1-norm ×3.5 sweep row in all four cities, 96 values in all. From the copied sweeps, the
smallest v1-norm scale containing at least 98.5% of detection-mode aprons is ×2.0 in São Paulo, ×2.5 in
Paterson, ×3.5 in Richmond and ×4.0 in Annapolis, RampNet's round 3; its round-2 Richmond figures,
geo-v1.5 containment 0.996 and an apron aspect of 3.29:1, are in the same files.

### 5.2 Every rule on the gold (pooled, 658 ramps)

| rule | fill p50 | fill log-sd [95%] | fill p90/p10 | R² [95%] | clearing [95%] | containment | window p50 | vertical fill p50 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| v2 ×2.5 (shipped) | 0.371 | 0.428 [0.395, 0.459] | 2.97 | 0.570 [0.518, 0.622] | 74.8% [70.3%, 79.0%] | 0.944 | 24.9° | 0.175 |
| v2 ×2.0 | 0.462 | 0.428 [0.396, 0.459] | 2.97 | 0.565 [0.513, 0.616] | 57.6% [52.6%, 62.3%] | 0.886 | 19.9° | 0.218 |
| v2 ×3.0 | 0.310 | 0.430 [0.397, 0.461] | 2.97 | 0.579 [0.528, 0.631] | 84.2% [80.3%, 87.8%] | 0.973 | 29.8° | 0.147 |
| v3 5.8 m (shipped) | 0.370 | 0.406 [0.374, 0.435] | 2.78 | 0.612 [0.557, 0.665] | 75.2% [70.9%, 79.6%] | 0.944 | 24.6° | 0.170 |
| v3 6.0 m | 0.359 | 0.406 [0.375, 0.436] | 2.78 | 0.611 [0.557, 0.664] | 76.7% [72.4%, 80.8%] | 0.950 | 25.5° | 0.165 |
| option A ×2.2 | 0.368 | 0.402 [0.371, 0.431] | 2.73 | 0.604 [0.549, 0.657] | 77.4% [73.1%, 81.3%] | 0.944 | 23.8° | 0.170 |
| option A ×2.5 | 0.325 | 0.403 [0.373, 0.433] | 2.73 | 0.600 [0.546, 0.653] | 82.8% [78.8%, 86.4%] | 0.965 | 27.0° | 0.151 |
| v1-norm ×1.0, square | 0.923 | 0.428 [0.396, 0.459] | 2.97 | 0.565 [0.513, 0.616] | 4.3% [2.4%, 6.3%] | 0.368 | 9.9° | 0.291 |
| v1-norm ×3.5, square | 0.264 | 0.428 [0.396, 0.459] | 2.97 | 0.565 [0.513, 0.616] | 90.7% [87.8%, 93.6%] | 0.991 | 34.8° | 0.083 |
| geo-v1.5 2.5 m, square | 0.209 | 0.413 [0.381, 0.441] | 2.85 | 0.600 [0.545, 0.659] | 96.8% [95.2%, 98.2%] | 0.994 | 47.7° | 0.063 |
| geo-v1.5 1.7 m, square | 0.145 | 0.436 [0.402, 0.466] | 3.08 | 0.564 [0.508, 0.623] | 98.5% [97.4%, 99.4%] | 1.000 | 70.2° | 0.044 |

Within a family, the dispersion metrics barely move with the constant (v2 ×2.0, ×2.5 and ×3.0 all have a fill
p90/p10 of 2.97), while clearing and containment move a lot: the reason criterion 1 compares at matched fill
p50 and lets neither check rank rules. v1-norm is v2's base, so its fill dispersion is v2's; geo-v1.5 is v3's
flat-ground form, near v3 at RampNet's 2.5 m and more dispersed at 1.7 m.

By stratum, for the three 3:2 candidates at matched fill (v2 ×2.5 / v3 5.8 m / option A ×2.2):

| stratum | n | fill log-sd v2 / v3 / A | R² v2 / v3 / A | clearing v2 / v3 / A | isotonic ceiling [95%] |
|---|---:|---:|---:|---:|---:|
| **pooled** | 658 | 0.428 / 0.406 / 0.402 | 0.570 / 0.612 / 0.604 | 74.8% / 75.2% / 77.4% | 0.647 [0.604, 0.711] |
| Richmond | 299 | 0.421 / 0.402 / 0.400 | 0.568 / 0.595 / 0.587 | 74.2% / 74.6% / 75.9% | 0.653 [0.597, 0.735] |
| São Paulo | 119 | 0.335 / 0.312 / 0.295 | 0.743 / 0.790 / 0.782 | 95.0% / 95.0% / 95.8% | 0.838 [0.765, 0.924] |
| Paterson | 109 | 0.327 / 0.296 / 0.279 | 0.747 / 0.798 / 0.792 | 92.7% / 92.7% / 95.4% | 0.841 [0.783, 0.913] |
| Annapolis | 131 | 0.445 / 0.427 / 0.429 | 0.501 / 0.530 / 0.522 | 42.7% / 44.3% / 48.9% | 0.585 [0.477, 0.741] |
| GSV | 228 | 0.330 / 0.304 / 0.287 | 0.747 / 0.796 / 0.789 | 93.9% / 93.9% / 95.6% | 0.833 [0.780, 0.896] |
| Mapillary | 430 | 0.447 / 0.427 / 0.424 | 0.535 / 0.566 / 0.558 | 64.7% / 65.3% / 67.7% | 0.611 [0.555, 0.691] |

### 5.3 Criterion 2: the paired comparisons

| comparison | metric | pooled difference [95%] | Richmond / São Paulo / Paterson / Annapolis | criterion 2 | sign holds in all four held-out folds |
|---|---|---:|---:|---|---|
| option A − v2 | fill log-sd | −0.0259 [−0.0401, −0.0121] | −0.021 / −0.040 / −0.048 / −0.016 | option A better | yes |
| option A − v2 | fill p90/p10 | −0.2427 [−0.4535, −0.0255] | −0.226 / −0.102 / −0.078 / −0.071 | option A better | yes |
| option A − v2 | R² | +0.0335 [+0.0151, +0.0509] | +0.019 / +0.040 / +0.045 / +0.021 | option A better | yes |
| v3 − option A | fill log-sd | +0.0034 [−0.0046, +0.0115] | +0.002 / +0.017 / +0.017 / −0.002 | not distinguishable | no |
| v3 − option A | fill p90/p10 | +0.0454 [−0.0866, +0.1855] | +0.006 / +0.027 / −0.121 / −0.141 | not distinguishable | no |
| v3 − option A | R² | +0.0080 [+0.0029, +0.0136] | +0.008 / +0.008 / +0.006 / +0.008 | v3 better | yes |
| v3 − v2 | fill log-sd | −0.0225 [−0.0302, −0.0150] | −0.019 / −0.022 / −0.031 / −0.018 | v3 better | yes |
| v3 − v2 | fill p90/p10 | −0.1972 [−0.3395, −0.0300] | −0.221 / −0.075 / −0.199 / −0.212 | v3 better | yes |
| v3 − v2 | R² | +0.0414 [+0.0246, +0.0585] | +0.027 / +0.048 / +0.051 / +0.028 | v3 better | yes |

The held-out folds re-select v3's width and option A's scale on the other three cities (criterion (a)) and read
the held-out city's difference. Because the discriminating metrics are scale-invariant apart from the clamps,
the largest gap between a fold's difference and the same city's in-sample difference, over all 36 cells, is
0.0118 (v3 − option A on p90/p10); on R² for v3 − option A it is 0.0008. So "holds out of sample" adds almost
nothing to "all four cities agree" here, and criterion 7's "high" (which needs it) follows from the letter of
that criterion rather than from an independent test. Every row above that reads one side better has all four
cities agreeing, so criterion 2's three-of-four clause changed no verdict either.

### 5.4 Out of sample (question 4)

| held out | rule, criterion | constant | clearing [95%] | misses the 45% floor | fill p50 [95%] | p50 in 0.28-0.44 |
|---|---|---:|---:|---|---:|---|
| Richmond | v2 ×2.5 (not cross-validated) | ×2.5 | 74.2% [67.0%, 80.9%] | no | 0.378 [0.350, 0.407] | yes |
| Richmond | v2, band centre | ×2.55 | 74.9% [67.6%, 81.5%] | no | 0.371 [0.344, 0.399] | yes |
| Richmond | v3, match v2 | 5.6 m | 71.6% [63.7%, 78.5%] | no | 0.407 [0.370, 0.429] | yes |
| Richmond | v3, band centre | 5.8 m | 74.6% [66.8%, 81.2%] | no | 0.394 [0.358, 0.415] | yes |
| Richmond | option A, match v2 | ×2.1 | 70.6% [63.1%, 77.7%] | no | 0.414 [0.376, 0.436] | yes |
| Richmond | option A, band centre | ×2.15 | 73.6% [66.4%, 80.3%] | no | 0.405 [0.367, 0.426] | yes |
| São Paulo | v2 ×2.5 (not cross-validated) | ×2.5 | 95.0% [89.2%, 99.2%] | no | 0.322 [0.301, 0.368] | yes |
| São Paulo | v2, band centre | ×2.65 | 95.0% [89.2%, 99.2%] | no | 0.308 [0.284, 0.347] | yes |
| São Paulo | v3, match v2 | 6.1 m | 95.0% [88.5%, 100.0%] | no | 0.316 [0.294, 0.337] | yes |
| São Paulo | v3, band centre | 6.4 m | 96.6% [92.2%, 100.0%] | no | 0.303 [0.280, 0.323] | yes |
| São Paulo | option A, match v2 | ×2.3 | 96.6% [92.2%, 100.0%] | no | 0.298 [0.286, 0.319] | yes |
| São Paulo | option A, band centre | ×2.4 | 96.6% [92.2%, 100.0%] | no | 0.286 [0.278, 0.305] | yes |
| Paterson | v2 ×2.5 (not cross-validated) | ×2.5 | 92.7% [84.4%, 97.8%] | no | 0.315 [0.284, 0.356] | yes |
| Paterson | v2, band centre | ×2.65 | 94.5% [87.7%, 98.4%] | no | 0.297 [0.273, 0.336] | yes |
| Paterson | v3, match v2 | 6.0 m | 95.4% [89.4%, 99.2%] | no | 0.319 [0.287, 0.343] | yes |
| Paterson | v3, band centre | 6.4 m | 96.3% [90.6%, 100.0%] | no | 0.300 [0.269, 0.326] | yes |
| Paterson | option A, match v2 | ×2.25 | 95.4% [89.4%, 99.2%] | no | 0.315 [0.294, 0.342] | yes |
| Paterson | option A, band centre | ×2.4 | 95.4% [89.4%, 99.2%] | no | 0.296 [0.275, 0.321] | yes |
| Annapolis | v2 ×2.5 (not cross-validated) | ×2.5 | 42.7% [32.3%, 52.6%] | no | 0.519 [0.468, 0.588] | no |
| Annapolis | v2, band centre | ×2.45 | 41.2% [30.8%, 51.1%] | no | 0.529 [0.478, 0.600] | no |
| Annapolis | v3, match v2 | 5.9 m | 45.8% [35.3%, 55.6%] | no | 0.505 [0.458, 0.567] | no |
| Annapolis | v3, band centre | 5.7 m | 42.7% [32.8%, 52.4%] | no | 0.523 [0.473, 0.584] | no |
| Annapolis | option A, match v2 | ×2.2 | 48.9% [38.6%, 58.3%] | no | 0.506 [0.458, 0.554] | no |
| Annapolis | option A, band centre | ×2.15 | 45.0% [33.6%, 55.2%] | no | 0.517 [0.468, 0.567] | no |

Annapolis held out is the only fold whose fill p50 leaves the 0.28-0.44 band, under every rule, but its
clearing interval reaches past 45% under every rule, so by the pre-stated definition no constant chosen on
the other three cities "misses" it. Its 131 ramps on 42 panos are too few to say that the pooled constant
fails it. ×2.5 itself is not cross-validated: the judge chose it on ramps from these four cities and the
verdicts are missing (E7), so question 4 stays open for ×2.5.

### 5.5 D2: 5.8 m against 6.0 m

| criterion | selected | replicates 2.5% / 50% / 97.5% | replicates selecting 5.8 m | selecting 6.0 m |
|---|---:|---:|---:|---:|
| match v2's fill p50 | 5.8 m | 5.6 / 5.8 / 6.1 m | 28.9% | 10.7% |
| band centre (fill p50 nearest 0.36) | 6.0 m | 5.7 / 6.0 / 6.5 m | 16.8% | 14.4% |

Each width sits inside the other criterion's replicate range. The wide 3.0-12.0 m grid gives the same
distribution, so the v3 study's 4.0-8.0 m grid did not truncate it.

### 5.6 D6: does a provider or a city need its own width? (question 5)

| group | band-centre width [95%] | v2-matched width [95%] |
|---|---:|---:|
| GSV | 5.3 m [5.1, 5.6] | 6.0 m [5.6, 6.2] |
| Mapillary | 6.8 m [6.4, 7.3] | 6.0 m [5.7, 6.2] |
| Richmond | 6.4 m [5.8, 6.7] | 6.1 m [5.8, 6.3] |
| São Paulo | 5.3 m [4.9, 5.7] | 6.0 m [5.4, 6.2] |
| Paterson | 5.3 m [4.8, 5.7] | 6.1 m [5.6, 6.5] |
| Annapolis | 8.5 m [7.7, 10.0] | 5.7 m [5.4, 6.0] |
| Mapillary − GSV | +1.5 m [+1.0, +2.0] | +0.0 m [−0.3, +0.4] |
| Annapolis − Richmond | +2.1 m [+1.2, +3.7] | −0.4 m [−0.7, +0.1] |

Under the pre-stated D6 criterion (the band-centre width), the Mapillary width differs from the GSV width, and
Annapolis from Richmond, so criterion 5's "per city" clause is met, with one city per cell on each side. What
that shows is narrower than "per provider": the replicates resample panos inside four fixed cities, so the
intervals carry no between-city variance, and the gap inside Mapillary (Annapolis − Richmond, +2.1 m) is larger
than the gap between providers (+1.5 m). Both Mapillary cities need a wider context than both GSV cities
(Richmond, the narrower of the two, 6.4 m [5.8, 6.7] against GSV's 5.3 m [5.1, 5.6]); whether that is the
provider, the imagery or the cities, this gold cannot say. The v2-matched
widths do not differ: v3's shape relative to v2's is the same across providers, and it is the ramps' angular
size, not the rule's shape, that separates them (Annapolis's apron aspect is also the widest, below). The
Annapolis band-centre width's interval runs to 10.0 m: v3 needs a far wider context there to reach fill 0.36.

### 5.7 The tilt arm (#197's prerequisite), on the 228 GSV ramps

**Power first** (`power_first.json`, committed before any real apron was scored under a tilt configuration):
the share of 200 simulations in which criterion 6 reads **g.y better** when g.y is the truth.

| rule | ×1 | ×1.5 | ×2 | ×3 | ×4 | ×6 | ×8 | minimum detectable multiplier |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| v2 | 0.550 | 0.855 | 0.965 | 0.995 | 1.000 | 1.000 | 1.000 | ×1.5 |
| v3 | 0.610 | 0.925 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 | ×1.5 |

So at the modelled tilt the test had about even odds of seeing a real g.y advantage, and better than 80% at
1.5 times it. The power step looked one way only. Run both ways after the result (`power_both_ways`, at review),
at the modelled tilt: with the truth at g.y the test read **r.y better** in 0.0% of 200 simulations for v2 and
0.0% for v3, and with the truth at r.y it read r.y better in 54.5% (v2) and 69.5% (v3). So a wrong-sign reading
is not a likely product of noise in this simulation. The first of those runs repeats the power-first run's
question (the same test, model and multiplier, 200 simulations each, with seeds 1864 and 1860): it reads g.y
better in 55.0% for v2, as the power-first run did, and in 68.5% for v3 against the power-first 61.0%. With a
binomial standard error of about 3.4 points on each, that gap is simulation noise, not a second quantity. Its scatter is independent per ramp, while the real
residuals cluster by pano; the simulation does not model that. The configurations:

| rule | configuration | fill p50 | fill log-sd | fill p90/p10 | R² | clearing | containment | window p50 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| v2 | S-rig | 0.319 | 0.330 | 2.04 | 0.747 | 93.9% | 0.987 | 28.0° |
| v2 | S-grav | 0.320 | 0.344 | 2.05 | 0.720 | 94.3% | 0.987 | 26.4° |
| v2 | Off | 0.320 | 0.344 | 2.05 | 0.720 | 94.3% | 0.982 | 26.4° |
| v2 | S-neg | 0.317 | 0.339 | 2.16 | 0.720 | 92.5% | 0.987 | 26.9° |
| v2 | S-grav-noise | 0.323 | 0.343 | 2.10 | 0.720 | 95.2% | 0.982 | 26.5° |
| v3 | S-rig | 0.331 | 0.304 | 1.92 | 0.796 | 93.9% | 0.982 | 30.2° |
| v3 | S-grav | 0.327 | 0.316 | 1.90 | 0.775 | 93.9% | 0.982 | 27.4° |
| v3 | Off | 0.327 | 0.316 | 1.90 | 0.775 | 93.9% | 0.982 | 27.4° |
| v3 | S-neg | 0.334 | 0.323 | 2.11 | 0.748 | 92.1% | 0.987 | 28.2° |
| v3 | S-grav-noise | 0.330 | 0.316 | 1.92 | 0.774 | 93.9% | 0.982 | 27.6° |

| rule | difference | metric | pooled [95%] | Paterson | São Paulo | criterion 2 |
|---|---|---|---:|---:|---:|---|
| v2 | S-grav − S-rig | fill log-sd | +0.0132 [+0.0015, +0.0246] | +0.006 | +0.019 | S-rig better |
| v2 | S-grav − S-rig | R² | −0.0272 [−0.0488, −0.0039] | −0.018 | −0.035 | S-rig better |
| v2 | S-grav − S-neg | fill log-sd | +0.0045 [−0.0205, +0.0268] | −0.008 | +0.015 | not distinguishable |
| v2 | S-grav − S-neg | R² | −0.0008 [−0.0408, +0.0474] | +0.017 | −0.017 | not distinguishable |
| v2 | S-neg − S-rig | fill log-sd | +0.0087 [−0.0034, +0.0227] | +0.014 | +0.004 | not distinguishable |
| v2 | S-neg − S-rig | R² | −0.0264 [−0.0557, −0.0042] | −0.035 | −0.018 | S-rig better |
| v2 | S-grav-noise − S-rig | fill log-sd | +0.0130 [+0.0011, +0.0253] | +0.008 | +0.017 | S-rig better |
| v2 | S-grav-noise − S-rig | R² | −0.0273 [−0.0521, −0.0027] | −0.023 | −0.032 | S-rig better |
| v2 | S-grav − S-rig at beta 0.88 | fill log-sd | +0.0114 [+0.0006, +0.0221] | +0.005 | +0.017 | S-rig better |
| v2 | S-grav − S-rig at beta 0.88 | R² | −0.0232 [−0.0432, −0.0013] | −0.015 | −0.031 | S-rig better |
| v2 | S-grav − S-rig at beta 1.00 | fill log-sd | +0.0144 [+0.0021, +0.0264] | +0.007 | +0.021 | S-rig better |
| v2 | S-grav − S-rig at beta 1.00 | R² | −0.0301 [−0.0529, −0.0055] | −0.021 | −0.039 | S-rig better |
| v3 | S-grav − S-rig | fill log-sd | +0.0117 [−0.0012, +0.0237] | +0.008 | +0.015 | not distinguishable |
| v3 | S-grav − S-rig | R² | −0.0211 [−0.0441, +0.0040] | −0.015 | −0.027 | not distinguishable |
| v3 | S-grav − S-neg | fill log-sd | −0.0075 [−0.0360, +0.0186] | −0.017 | +0.001 | not distinguishable |
| v3 | S-grav − S-neg | R² | +0.0263 [−0.0162, +0.0763] | +0.044 | +0.011 | not distinguishable |
| v3 | S-neg − S-rig | fill log-sd | +0.0192 [+0.0039, +0.0369] | +0.025 | +0.014 | S-rig better |
| v3 | S-neg − S-rig | R² | −0.0474 [−0.0800, −0.0217] | −0.059 | −0.038 | S-rig better |
| v3 | S-grav-noise − S-rig | fill log-sd | +0.0120 [−0.0011, +0.0235] | +0.010 | +0.014 | not distinguishable |
| v3 | S-grav-noise − S-rig | R² | −0.0222 [−0.0461, +0.0041] | −0.021 | −0.023 | not distinguishable |
| v3 | S-grav − S-rig at beta 0.88 | fill log-sd | +0.0098 [−0.0022, +0.0210] | +0.006 | +0.013 | not distinguishable |
| v3 | S-grav − S-rig at beta 0.88 | R² | −0.0171 [−0.0384, +0.0059] | −0.012 | −0.022 | not distinguishable |
| v3 | S-grav − S-rig at beta 1.00 | fill log-sd | +0.0132 [−0.0003, +0.0256] | +0.009 | +0.016 | not distinguishable |
| v3 | S-grav − S-rig at beta 1.00 | R² | −0.0242 [−0.0482, +0.0024] | −0.018 | −0.030 | not distinguishable |

**As pre-stated.** Criterion 6 reads **r.y better** for v2 and **not distinguishable** for v3; the
negated-pose control (S-grav against S-neg) is **not distinguishable** for both. For v3 the criteria file's
reading applies as written: *the gold cannot tell, and the recommendation on #197's prerequisite is to keep
sizing at the stored y on physical grounds; since g.y against g-.y is also not distinguishable, the gold cannot
see tilt at all* (under v3). For v2 the criteria pre-stated no reading of "r.y better"; the one in section 7 is
written after the result.

**After the result, and not pre-stated.** The rest of this subsection was read after the numbers above existed.

- S-neg − S-rig is not a comparison the criteria file defines (it names S-grav against S-rig, and S-grav against
  S-neg). It was computed by the committed code and is read here as description.
- Under **v2**, g.y and g-.y, which sit on either side of r.y, are each worse than r.y by similar amounts (fill
  log-sd +0.0132 and +0.0087, R² −0.0272 and −0.0264). A random-shift check added at review sizes at r.y plus
  each city's own g.y − r.y shifts reassigned at random with a random sign (500 draws): 30.8% of those draws
  raise fill log-sd at least as much as S-grav and 43.2% lower R² at least as much. So under v2 S-grav is an
  ordinary pose-sized perturbation of the sizing y: any such perturbation hurts, the modelled direction no less
  than a random one. That is consistent with r.y being the right coordinate on this gold.
- Under **v3** it is not: S-neg is worse than S-grav (fill log-sd +0.0192 against +0.0117, R² −0.0474 against
  −0.0211), and 77.2% and 89.6% of random shifts are at least as harmful as S-grav. The modelled direction does
  a little better than a random one: a small hint towards the plan's prior, inside its interval.
- Under v3 the gold is **not** blind to a pose-sized change of the sizing y: S-neg − S-rig excludes 0 on both
  metrics (fill log-sd +0.0192 [+0.0039, +0.0369], R² −0.0474 [−0.0800, −0.0217], both cities agreeing). What
  is not distinguishable is g.y from r.y, and g.y from g-.y. "Cannot see tilt at all" above is the criteria
  file's label for that pair of verdicts, kept as the pre-stated reading; it does not mean v3's windows are
  insensitive to the sizing y.
- The isotonic ceiling (descriptive, not a criterion) explains R² 0.833 of the GSV aprons' log width at r.y and
  0.807 at g.y. For v2 the main result holds at beta 0.88 and 1.0 and with click noise; for v3 every one of
  those rows has the same sign and none is distinguishable.

Smaller things this arm settles:

- **Off against S-grav is model-conditional** (a noiseless modelled click and the full leak beta): it changes
  containment by −0.0044 [−0.0146, 0.0000] under v2 and by 0.000 under v3, so at these window sizes the
  centre shift rarely pushes an apron out. It restates the tilt study's S3 on another sample and is not
  evidence about real clicks, which rests on that study's endpoint C.
- Sizing at g.y moves 21.5% of v2 windows and 28.9% of v3 windows by more than 10%.
- Re-selecting the v3 width with the GSV ramps sized at g.y gives 5.8 m matched and 6.0 m at the band
  centre, the same as at r.y.
- The 430 Mapillary ramps have no pose; production files them as `no_pose` under `--tilt-correction`.

### 5.8 Shape (question 6)

The aprons are wide: apron width over height p50 is 3.333 pooled (Richmond 3.448, São Paulo 3.211, Paterson
3.055, Annapolis 3.618). A 3:2 window at the same width as a square one is two thirds as tall, and neither
shape comes close to the apron's own aspect: vertical fill p50 is 0.175 under v2 ×2.5 and 0.083 under v1-norm
×3.5, the square scale RampNet needed to contain 99.5% of Richmond's detection-mode aprons. The judge found framing barely moved with aspect (E7). No model
experiment varied shape, and none here measures gnomonic against equirect on pixels; question 6 is answered
for shape and for the tilt term, and stays open for projection.

### 5.9 Label types (question 8)

Each rule's window at the depression percentiles of every label type in the clamp census (production labels,
not gold). It shows where types differ; it validates no rule for them.

| label type | n | depression p10 / p50 / p90 / p99 | v2 window | v3 5.8 m window | option A ×2.2 window |
|---|---:|---:|---:|---:|---:|
| Crosswalk | 14,697 | 7.9° / 15.8° / 32.4° / 53.5° | 22.7° / 34.1° / 90.0° / 90.0° | 21.3° / 38.5° / 76.2° / 90.0° | 19.9° / 41.7° / 89.2° / 89.2° |
| CurbRamp | 149,837 | 7.8° / 14.8° / 28.0° / 44.7° | 22.7° / 32.2° / 90.0° / 90.0° | 21.3° / 36.2° / 66.7° / 90.0° | 19.9° / 38.5° / 88.6° / 89.2° |
| NoCurbRamp | 61,277 | 9.3° / 16.3° / 28.4° / 43.2° | 24.2° / 35.2° / 90.0° / 90.0° | 23.5° / 39.7° / 67.6° / 90.0° | 22.5° / 43.4° / 89.2° / 89.2° |
| NoSidewalk | 81,998 | 7.1° / 14.9° / 26.2° / 41.0° | 21.9° / 32.4° / 85.4° / 90.0° | 20.2° / 36.4° / 62.7° / 90.0° | 18.7° / 38.8° / 80.7° / 89.2° |
| Obstacle | 53,904 | 6.4° / 14.2° / 25.8° / 38.7° | 21.3° / 31.2° / 80.9° / 90.0° | 19.4° / 34.9° / 61.7° / 89.6° | 17.8° / 36.7° / 79.0° / 89.2° |
| Occlusion | 2,648 | 4.9° / 12.4° / 21.6° / 30.4° | 20.1° / 28.2° / 52.4° / 90.0° | 17.7° / 30.5° / 52.3° / 72.1° | 15.9° / 30.9° / 62.5° / 89.2° |
| Other | 1,666 | 6.9° / 16.3° / 31.3° / 52.1° | 21.8° / 35.3° / 90.0° / 90.0° | 20.0° / 39.9° / 74.0° / 90.0° | 18.4° / 43.5° / 89.2° / 89.2° |
| Signal | 3,544 | 3.3° / 9.0° / 19.8° / 36.9° | 18.9° / 23.9° / 44.9° / 90.0° | 16.3° / 23.1° / 48.0° / 85.9° | 14.4° / 22.0° / 55.6° / 89.2° |
| SurfaceProblem | 66,777 | 10.3° / 17.3° / 27.2° / 42.1° | 25.4° / 37.6° / 90.0° / 90.0° | 25.6° / 42.1° / 65.0° / 90.0° | 24.9° / 46.8° / 85.3° / 89.2° |

### 5.10 Camera heights (question 7)

| height | value | where | what it is |
|---|---:|---|---|
| geo-v1.5 GEO_CAM_H_M | 2.5 m | RampNet scripts/analysis/crop_window_eval.py | the flat-ground rule's one free parameter; it absorbs every error of the flat-ground model |
| geo-v1.5 at 1.7 m | 1.7 m | RampNet docs/crop_window_eval.md, round 2 | the height at which geo-v1.5 reconciles with the Richmond gold: a fitted value, not a measurement |
| V3_CAMERA_HEIGHT_M | 2.34122 m | sidewalk_panorama_tools.ps_math.BLEND_CAMERA_HEIGHT_M | the lle #3 cotangent blend's calibration constant, fitted with the blend |
| auto-labeler issue 40 | 2.21 m | sidewalk-auto-labeler issue 40 | a measured median GSV camera height |

The identification limit is exact: v3's blend distance is proportional to the camera height at every
depression, so its window depends on W/h alone. Scaling W with h reproduces every v3 window to 2.8e-14°.
So on this gold a per-city context width and a per-provider camera height are one degree of freedom, and the
four heights cannot be reconciled by fitting; they are four different quantities.

### 5.11 The tagger, re-read by each rule's window (question 2; PR-B)

Criteria: [`plans/2026-12-08-issue-186-tagger-reanalysis-plan.md`](plans/2026-12-08-issue-186-tagger-reanalysis-plan.md),
commit `578b27e`, committed before any figure by window stratum existed. They restate section 2.5 of the plan,
which was written after the full-test mAPs and the planner's depression bands had been seen, so **the most this
section can support is "consistent with"**, and only for one sentence fixed in advance. Jon confirmed every
criterion as written on 2026-12-12 (J3), with the copied-data layout (J1) and the four method choices; the
criteria file keeps its pre-confirmation wording, as committed.

**What was re-read.** RampNet's tagger FOV experiment (E6): eight arms trained and tested at fixed fields of view
(the #178 control; fov25, fov50 and fov90 at seed 86; fov25 and fov90 at seed 87; fov25px57 and fov25px122,
fov25 crops downsampled to fov90's and fov50's pixels per degree). Their committed logits on the common
test set, the truth from each arm's own labels file, the scores files that record each arm's mAP, the cut input
and the common split were copied from RampNet `637cf00` with `git show` (`data/2026-11-22-crop-sizing-consolidation/tagger/`;
every file used is byte-identical at `8d8d8ee`, the commit PR-A read). Nothing was retrained. The test set is 2,182
labels on 1,868 panos in ten cities, all GSV; 957 of them are leak-free (no training label on their pano).
Labels are keyed by `city:label_id`: 1,045 `label_id` values recur across cities, so a join on `label_id`
alone would cross-match 1,170 rows.

**The gate.** Every arm's full-test and leak-free mAP over RampNet's eight scored tags, computed here from the
logits (a float32 sigmoid, AP with tied scores grouped), equals its scores file to 6 decimals. The study reads
nothing by stratum unless all sixteen match.

| arm | RampNet run | full test: this script | committed | leak-free: this script | committed |
|---|---|---:|---:|---:|---:|
| control | `control` | 0.354457 | 0.354457 | 0.370169 | 0.370169 |
| fov25 | `train_fov25_final` | 0.349421 | 0.349421 | 0.360890 | 0.36089 |
| fov50 | `train_fov50_final` | 0.319403 | 0.319403 | 0.330696 | 0.330696 |
| fov90 | `train_fov90_final` | 0.280352 | 0.280352 | 0.278607 | 0.278607 |
| fov25_s87 | `train_fov25_s87_final` | 0.324366 | 0.324366 | 0.318546 | 0.318546 |
| fov90_s87 | `train_fov90_s87_final` | 0.274062 | 0.274062 | 0.276704 | 0.276704 |
| fov25px57 | `train_fov25px57_final` | 0.322337 | 0.322337 | 0.331809 | 0.331809 |
| fov25px122 | `train_fov25px122_final` | 0.340993 | 0.340993 | 0.361638 | 0.361638 |

**The windows.** Each rule's window is `CropRunner.crop_window_fov_deg` at the label's stored y. v2 cuts 70° or
wider for 304 of the 2,182 test labels; v3 for 161.

| rule | labels | n | window p10 / p50 / p90 | < 37.5° | 37.5° to 70° | ≥ 70° |
|---|---|---:|---:|---:|---:|---:|
| v2 | all, every split | 10,848 | 23.4° / 32.4° / 89.9° | 6,934 (63.9%) | 2,481 (22.9%) | 1,433 (13.2%) |
| v2 | test | 2,182 | 23.5° / 32.9° / 90.0° | 1,324 (60.7%) | 554 (25.4%) | 304 (13.9%) |
| v3 | all, every split | 10,848 | 22.3° / 36.5° / 63.5° | 5,733 (52.8%) | 4,354 (40.1%) | 761 (7.0%) |
| v3 | test | 2,182 | 22.6° / 37.1° / 65.0° | 1,112 (51.0%) | 909 (41.7%) | 161 (7.4%) |

**Each arm's mAP by stratum** (points; intervals are in the artifact). A tag with fewer than 10 positives in a
stratum is left out of it, and every stratum has its own tag mix, so read along a row, not down a column.

| rule | stratum | n | tags left out (positives) | control | fov25 | fov50 | fov90 | fov25_s87 | fov90_s87 | fov25px57 | fov25px122 |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| both | all test rows | 2,182 | none | 0.3545 | 0.3494 | 0.3194 | 0.2804 | 0.3244 | 0.2741 | 0.3223 | 0.3410 |
| v2 | window < 37.5° | 1,324 | steep (9) | 0.3794 | 0.3448 | 0.3250 | 0.2819 | 0.3507 | 0.2905 | 0.3428 | 0.3562 |
| v2 | window 37.5° to 70° | 554 | pooled-water (7) | 0.3986 | 0.4106 | 0.3995 | 0.3627 | 0.3799 | 0.3401 | 0.3986 | 0.4078 |
| v2 | window ≥ 70° | 304 | not-level-with-street (8), steep (4) | 0.5301 | 0.5338 | 0.4777 | 0.4209 | 0.4149 | 0.3679 | 0.4155 | 0.4956 |
| v3 | window < 37.5° | 1,112 | steep (6) | 0.3699 | 0.3328 | 0.3115 | 0.2699 | 0.3380 | 0.2827 | 0.3375 | 0.3460 |
| v3 | window 37.5° to 70° | 909 | none | 0.3932 | 0.4019 | 0.3681 | 0.3156 | 0.3527 | 0.3179 | 0.3614 | 0.3824 |
| v3 | window ≥ 70° | 161 | not-enough-landing-space (6), not-level-with-street (3), pooled-water (4), steep (1) | 0.5924 | 0.5715 | 0.5448 | 0.5269 | 0.4555 | 0.4783 | 0.4801 | 0.5505 |

**The contrasts**, each paired on the same 2,000 pano replicates (panos resampled within city, seed 1865).
Cross-entropy is reported beside mAP and never read as a verdict. Percentiles are `pct`'s nearest rank, index
round(q/100 × (n − 1)), PR-A's and the v2 study's convention: of 2,000 replicates, the 2.5th percentile is the
51st smallest. A reading is of one bootstrap draw, so a bound within about 0.001 of 0 can read otherwise at
another seed: fov25px122 − fov50 on all test rows (+0.0216 [+0.0002, +0.0463]) reads "includes 0" at seed 1
and "above 0" at seeds 2 to 5, while the reading's own cell reads the same at all five
(`review1/tagger_seed_check.py`, output beside it; review 1, nit 2).

| rule | stratum | contrast | Δ mAP [95%] | reading | Δ cross-entropy [95%] (lower is better) | reading |
|---|---|---|---:|---|---:|---|
| both | all test rows | fov50 − fov25 | −0.0300 [−0.0527, −0.0075] | below 0 | −0.0342 [−0.0522, −0.0159] | below 0 |
| both | all test rows | fov90 − fov25 | −0.0691 [−0.0914, −0.0461] | below 0 | +0.1182 [+0.0924, +0.1434] | above 0 |
| both | all test rows | fov90 − fov25, seed 87 | −0.0503 [−0.0745, −0.0273] | below 0 | +0.0088 [−0.0137, +0.0313] | includes 0 |
| both | all test rows | fov25px57 − fov90 | +0.0420 [+0.0189, +0.0642] | above 0 | −0.0730 [−0.0981, −0.0461] | below 0 |
| both | all test rows | fov25px122 − fov50 | +0.0216 [+0.0002, +0.0463] | above 0 | +0.0560 [+0.0351, +0.0776] | above 0 |
| v2 | window < 37.5° | fov50 − fov25 | −0.0198 [−0.0545, +0.0142] | includes 0 | −0.0401 [−0.0678, −0.0112] | below 0 |
| v2 | window < 37.5° | fov90 − fov25 | −0.0630 [−0.0995, −0.0324] | below 0 | +0.1358 [+0.0996, +0.1719] | above 0 |
| v2 | window < 37.5° | fov90 − fov25, seed 87 | −0.0602 [−0.0936, −0.0242] | below 0 | +0.0219 [−0.0097, +0.0540] | includes 0 |
| v2 | window < 37.5° | fov25px57 − fov90 | +0.0609 [+0.0269, +0.0973] | above 0 | −0.0966 [−0.1343, −0.0611] | below 0 |
| v2 | window < 37.5° | fov25px122 − fov50 | +0.0312 [−0.0048, +0.0665] | includes 0 | +0.0450 [+0.0160, +0.0747] | above 0 |
| v2 | window 37.5° to 70° | fov50 − fov25 | −0.0111 [−0.0475, +0.0256] | includes 0 | −0.0502 [−0.0950, −0.0064] | below 0 |
| v2 | window 37.5° to 70° | fov90 − fov25 | −0.0479 [−0.0828, −0.0096] | below 0 | +0.1109 [+0.0593, +0.1688] | above 0 |
| v2 | window 37.5° to 70° | fov90 − fov25, seed 87 | −0.0398 [−0.0822, −0.0034] | below 0 | +0.0093 [−0.0472, +0.0639] | includes 0 |
| v2 | window 37.5° to 70° | fov25px57 − fov90 | +0.0359 [−0.0016, +0.0723] | includes 0 | −0.0705 [−0.1299, −0.0111] | below 0 |
| v2 | window 37.5° to 70° | fov25px122 − fov50 | +0.0083 [−0.0237, +0.0505] | includes 0 | +0.0964 [+0.0503, +0.1440] | above 0 |
| v2 | window ≥ 70° | fov50 − fov25 | −0.0561 [−0.1080, +0.0080] | includes 0 | −0.0146 [−0.0794, +0.0492] | includes 0 |
| v2 | window ≥ 70° | fov90 − fov25 | −0.1129 [−0.1676, −0.0544] | below 0 | +0.1776 [+0.0944, +0.2630] | above 0 |
| v2 | window ≥ 70° | fov90 − fov25, seed 87 | −0.0470 [−0.1151, +0.0166] | includes 0 | −0.0230 [−0.1013, +0.0520] | includes 0 |
| v2 | window ≥ 70° | fov25px57 − fov90 | −0.0054 [−0.0647, +0.0600] | includes 0 | −0.0504 [−0.1347, +0.0392] | includes 0 |
| v2 | window ≥ 70° | fov25px122 − fov50 | +0.0179 [−0.0366, +0.0770] | includes 0 | +0.0598 [−0.0073, +0.1296] | includes 0 |
| v3 | window < 37.5° | fov50 − fov25 | −0.0214 [−0.0599, +0.0158] | includes 0 | −0.0389 [−0.0700, −0.0068] | below 0 |
| v3 | window < 37.5° | fov90 − fov25 | −0.0630 [−0.1031, −0.0295] | below 0 | +0.1271 [+0.0882, +0.1676] | above 0 |
| v3 | window < 37.5° | fov90 − fov25, seed 87 | −0.0553 [−0.0912, −0.0152] | below 0 | +0.0263 [−0.0098, +0.0613] | includes 0 |
| v3 | window < 37.5° | fov25px57 − fov90 | +0.0676 [+0.0322, +0.1069] | above 0 | −0.1005 [−0.1433, −0.0626] | below 0 |
| v3 | window < 37.5° | fov25px122 − fov50 | +0.0345 [−0.0038, +0.0713] | includes 0 | +0.0359 [+0.0052, +0.0683] | above 0 |
| v3 | window 37.5° to 70° | fov50 − fov25 | −0.0338 [−0.0702, −0.0017] | below 0 | −0.0273 [−0.0552, +0.0027] | includes 0 |
| v3 | window 37.5° to 70° | fov90 − fov25 | −0.0863 [−0.1244, −0.0448] | below 0 | +0.1413 [+0.1011, +0.1810] | above 0 |
| v3 | window 37.5° to 70° | fov90 − fov25, seed 87 | −0.0348 [−0.0690, −0.0029] | below 0 | +0.0064 [−0.0295, +0.0410] | includes 0 |
| v3 | window 37.5° to 70° | fov25px57 − fov90 | +0.0458 [+0.0100, +0.0799] | above 0 | −0.0793 [−0.1210, −0.0384] | below 0 |
| v3 | window 37.5° to 70° | fov25px122 − fov50 | +0.0143 [−0.0124, +0.0465] | includes 0 | +0.0749 [+0.0428, +0.1063] | above 0 |
| v3 | window ≥ 70° | fov50 − fov25 | −0.0267 [−0.0939, +0.0511] | includes 0 | −0.0901 [−0.2137, +0.0273] | includes 0 |
| v3 | window ≥ 70° | fov90 − fov25 | −0.0446 [−0.1190, +0.0378] | includes 0 | +0.0850 [−0.0781, +0.2626] | includes 0 |
| v3 | window ≥ 70° | fov90 − fov25, seed 87 | +0.0228 [−0.0596, +0.1039] | includes 0 | −0.1628 [−0.3268, +0.0034] | includes 0 |
| v3 | window ≥ 70° | fov25px57 − fov90 | −0.0468 [−0.1211, +0.0428] | includes 0 | +0.0743 [−0.0850, +0.2492] | includes 0 |
| v3 | window ≥ 70° | fov25px122 − fov50 | +0.0058 [−0.0618, +0.0739] | includes 0 | +0.1314 [−0.0042, +0.2660] | includes 0 |

**The reading.** The criteria fixed one sentence and one cell: *models trained at a fixed 90° score below
fixed-25° models on the labels where v2 cuts 70° or wider*, read on seed 86's fov90 − fov25 mAP in v2's ≥ 70°
stratum. That interval is −0.1129 [−0.1676, −0.0544], below 0, so the sentence is **consistent with the data**.
The seed-87 pair, read beside it by the same rule, **does not agree**: −0.0470 [−0.1151, +0.0166] includes 0.
Two of the six tags that cell averages sit just over the rare-tag line, not-enough-landing-space and
pooled-water at 11 positives each, and pooled-water carries the largest per-tag difference: fov90 − fov25 AP
−0.2913 of the six differences' sum of −0.6775. Over the four tags with at least 25 positives, the point is
−0.0992 for seed 86 and −0.0199 for seed 87. That does not change the reading, which is the interval's and was
fixed first; it says how thin part of the cell is (review 1, nit 4).

What else the tables show is description, read after the numbers were seen:

- **The 90° deficit is not confined to the wide windows.** Seed 86's fov90 − fov25 is below 0 on all test rows
  (−0.0691 [−0.0914, −0.0461]) and in every stratum but v3's ≥ 70° (161 labels, includes 0), including the labels
  where v2 cuts its narrowest windows (−0.0630 [−0.0995, −0.0324]). Whether the deficit is larger where v2 cuts
  wide was not a pre-stated contrast, and the two seeds point opposite ways on it: seed 86 −0.1129 there against
  −0.0630 below 37.5°, seed 87 −0.0470 against −0.0602.
- **Not only pixels.** On all test rows, fov25 downsampled to fov90's pixels per degree still beats fov90
  (fov25px57 − fov90 +0.0420 [+0.0189, +0.0642]). In v2's ≥ 70° stratum that contrast is −0.0054 [−0.0647,
  +0.0600], so there the data cannot separate context from resolution.
- **Cross-entropy and mAP disagree in places.** fov50 has a lower mAP than fov25 on all test rows (−0.0300
  [−0.0527, −0.0075]) and a lower, better cross-entropy (−0.0342 [−0.0522, −0.0159]); seed 86's fov90 is far worse
  on cross-entropy than fov25 (+0.1182 [+0.0924, +0.1434]) where seed 87's is not distinguishable (+0.0088
  [−0.0137, +0.0313]).
- **An arm's own interval is not centred on its point** (control on all test rows: 0.3545 [0.3352, 0.3895]).
  The contrasts share their replicates, and their intervals sit close to centred (fov90 − fov25 above). Arm
  intervals are description only.

**Leak-free.** Scored only where every tag included in the stratum keeps 10 positives among its leak-free rows.

| rule | stratum | leak-free n | scored | Δ mAP fov50 − fov25 | Δ mAP fov90 − fov25 | Δ mAP fov90 − fov25, seed 87 | Δ mAP fov25px57 − fov90 | Δ mAP fov25px122 − fov50 |
|---|---|---:|---|---:|---:|---:|---:|---:|
| both | all test rows | 957 | yes | −0.0302 [−0.0649, +0.0017] | −0.0823 [−0.1174, −0.0473] | −0.0418 [−0.0826, −0.0056] | +0.0532 [+0.0190, +0.0856] | +0.0309 [+0.0027, +0.0663] |
| v2 | window < 37.5° | 542 | yes | −0.0275 [−0.0943, +0.0259] | −0.0935 [−0.1634, −0.0474] | −0.0506 [−0.1181, +0.0129] | +0.0679 [+0.0233, +0.1340] | +0.0274 [−0.0214, +0.0829] |
| v2 | window 37.5° to 70° | 263 | yes | −0.0183 [−0.0668, +0.0320] | −0.0316 [−0.0901, +0.0278] | −0.0262 [−0.0825, +0.0296] | +0.0216 [−0.0303, +0.0718] | +0.0327 [−0.0131, +0.0902] |
| v2 | window ≥ 70° | 152 | no: under 10 positives, not-enough-landing-space (9), pooled-water (7) | — | — | — | — | — |
| v3 | window < 37.5° | 450 | yes | −0.0446 [−0.1110, +0.0131] | −0.0953 [−0.1668, −0.0442] | −0.0391 [−0.1042, +0.0229] | +0.0637 [+0.0157, +0.1321] | +0.0391 [−0.0099, +0.1035] |
| v3 | window 37.5° to 70° | 425 | yes | −0.0239 [−0.0740, +0.0170] | −0.0765 [−0.1309, −0.0241] | −0.0297 [−0.0853, +0.0187] | +0.0577 [+0.0122, +0.1000] | +0.0215 [−0.0135, +0.0678] |
| v3 | window ≥ 70° | 82 | no: under 10 positives, narrow (7), surface-problem (6) | — | — | — | — | — |

v2's ≥ 70° cell is the one the reading lives in, and its 152 leak-free labels cannot be scored
(not-enough-landing-space 9, pooled-water 7), so the reading has no leak-free check.

**What this cannot say.** Each arm was trained on uniformly sized crops, so no figure here is what a model
trained on v2-, v3- or option A-sized crops would score. The tagger's crops are gnomonic, rendered with the
viewer's tilt and resized to 256 px, where CropRunner's are equirectangular 3:2; at the crop centre fov90 has
22% of fov25's pixels per degree (tan 12.5° / tan 45°). No tilt arm is possible (`cut_input.csv` has pitch and an empty roll column). Pooling
arms into one ranking to emulate a rule was not done, by the criteria.

## 6. Answers to the issue's questions

1. **Who is the default for?** Open. No experiment in any of the three repos scores a human consumer and a model
   consumer on the same crops. The store already records the rule per crop, so a rule per consumer is
   possible without a format change; whether it is wanted is a product decision.
2. **Model accuracy against the rule.** Re-read, not retrained (section 5.11). At fixed FOVs, RampNet's taggers
   score full-test mAP control 0.354457, fov25 0.349421, fov50 0.319403, fov90 0.280352, each reproduced to 6
   decimals from RampNet's logits, as are the seed-87 and resolution arms. On the 304 test labels where v2 cuts
   70° or wider, seed 86's fixed-90° tagger scores below its fixed-25° one (−0.1129 [−0.1676, −0.0544]), so the
   criteria's sentence is consistent with the data; seed 87's pair does not agree there, and the 90° deficit
   is as present where v2 cuts narrow windows. What a model trained on v2-, v3- or option A-sized crops would
   score is still open, and no offline analysis can answer it (section 9).
3. **A second judge.** Open: none was available, and the first judge's raw verdicts are missing. The snapshot
   of `PLAN-crop-clarity.md` (now in this repo) is the only record: 132 and 112 forced choices, 144 absolute
   judgements, "too tight" above fill 0.49 (95% CI 0.46-0.54), 68% clearing at ×2.5, and framing quality
   74% at 1:1, 3:2 and 2:1 alike.
4. **Out of sample.** Answered for clearing and the band (section 5.4); open for ×2.5 itself.
5. **Annapolis.** Section 5.6: its ramps subtend the largest angles, the per-provider and per-city band-centre
   widths differ, and the v2-matched widths do not, so it is the ramps (and possibly the Mapillary imagery,
   which this gold cannot separate from the city), not the rule's shape. Option A clears it best (48.9% held
   out), but no rule's held-out interval falls below the floor.
6. **Geometry.** Shape: section 5.8. Tilt: section 5.7, and it is the surprise of this report. Projection:
   open.
7. **One camera height.** Section 5.10: not reconcilable on this gold, by construction.
8. **Other label types.** Section 5.9 shows where their windows would land. All gold is curb ramps; a default
   for other types rests on no measurement here, and the evidence it would need is extent gold for them.

## 7. Decisions

| Decision | Recommendation | For | Against | Confidence |
|---|---|---|---|---|
| D1, flip to v3 | Do not flip yet | v3 beats v2 on all three discriminating metrics, out of sample in sign | v3-depth is unscored on the GSV gold (the candidate set is incomplete), option A beats v2 just as clearly, no model metric for rule-sized crops (section 5.11 re-reads fixed-FOV taggers only), human metrics in sample | low (criterion 7 caps it) |
| D2, 5.8 m or 6.0 m | Keep 5.8 m unless the band centre is preferred as a criterion | Criterion-only: each width is inside the other's replicate range | None from data | not a data question |
| D3, the flag name | No change | The code as it stands (`--sizing-rule {v2,v3,v3-depth}`, `--tilt-correction`) | No experiment bears on it | not a data question |
| D6, per-city width | Both Mapillary cities here need a wider context than both GSV cities, and Annapolis more than Richmond; do not ship a per-city or per-provider width on this | Mapillary − GSV and Annapolis − Richmond band-centre widths differ | Four fixed cities, one per cell, so provider, imagery and city are not separable; no held-out city misses the floor | moderate |
| D7, v3 or option A | v3, narrowly | v3 tracks the apron better (R², all four cities, holds out of sample) | Dispersion not distinguishable; option A clears more (77.4% against 75.2% pooled); R² is a squared correlation, blind to slope; the out-of-sample clause adds little on scale-invariant metrics | high on R² by the letter of criterion 7, moderate in substance; the rest not distinguishable |
| #197, size at stored or corrected y | v2: the gold prefers the corrected (rig) y. v3: as pre-stated, the gold cannot tell, and cannot see tilt at all; keep sizing at the stored y on physical grounds | v2: criterion 6 reads r.y better | v3 reads not distinguishable, with its control; the gold points are pixel-true detections, not PS clicks; the click is modelled; the v2 reason is unexplained, and the v3 random-shift check leans the other way | moderate for v2; Jon's call |

**The #197 sizing note.** The criteria pre-stated a reading only for "not distinguishable": keep sizing at the
stored y on physical grounds, and if the negated-pose control is also not distinguishable, say the gold cannot
see tilt at all. That is v3's outcome, and it is v3's answer: on this gold, under v3, sizing at the corrected y
cannot be told from sizing at the stored y, and the stored y stays. v2's outcome is the one the criteria did
not anticipate: the rig-frame depression predicts the apron better than the modelled gravity-frame depression,
against the physical prior. The reading of it that follows is written after the result. Untested explanations
for why r.y might win: the road, the sidewalk and the car tilt together (a street's grade and cross-slope tilt
the rig, and the ground under a nearby ramp shares that slope), so distance follows the rig frame more closely
than gravity; and the apron and the window are both measured in equirectangular pixels, whose horizontal
stretch, 1/cos(elevation) in the rig frame, follows r.y by construction (a smaller term, not quantified here).
If the first is right, `--tilt-correction` under v2 should size at the corrected y as well as centre on it. It
is not adopted here: production keeps sizing at the stored y (J7) until Jon decides, and a test on real PS
clicks (the tilt study's S4 had 14 pairs where its design needed 30) would settle it.

**Sequencing for #84.** Nothing here asks for a re-cut. If D1, D7, D6 or the #197 sizing change is taken, it
should ride #84's single pass with the tilt correction and the metadata re-export, after v3-depth has been
scored on the GSV gold, so that the rule is chosen once.

## 8. Deviations and wrong turns

- **The plan's physical prior for the tilt arm was wrong on this gold for v2.** The criteria did not pre-state
  what "r.y better" would mean for #197; the reading above is written after the result and is labelled so.
- **Review 1 of PR #254 corrected four readings in the first version of this report (head `cdca833`).** (1) It
  did not apply criterion 6's pre-stated reading to v3, whose outcome is exactly the pre-stated case ("not
  distinguishable", control also not distinguishable); it read v3 as "the same direction" and used the
  undistinguishable control as support for r.y without saying that this re-purposes the control after the
  result. The criteria file is unchanged; the report now applies the reading as written and labels the rest.
  (2) It said g.y and g-.y were "each worse than r.y by about the same amount" across every row; that holds for
  v2 and not for v3, where the negated pose is 1.6 to 2.2 times as bad, and it leaned on S-neg − S-rig, which the
  criteria do not define. (3) It rated D7 "high" without saying the out-of-sample clause adds almost nothing on
  scale-invariant metrics. (4) It called the D6 result "per provider", a unit four fixed cities cannot resolve.
  The random-shift check, the both-ways power check, the E14 fit on the gold panos and the fold-gap figure were
  added at review, after the result.
- **The snapshot redaction committed the path it removed.** The first version wrote the removed absolute path into
  `provenance.json` and the script, and the leak test could not see it (JSON doubles a backslash). Both now hold
  a pattern and the removed string's sha256; the test reads decoded JSON too. The path stays in the history of
  this branch; it was not rewritten.
- **The planner's pilot and this report quote the tilt shift differently.** The pilot used interpolated
  percentiles (`np.percentile`); this study uses nearest rank, so São Paulo's |dy| p90 reads 2.582° in the
  artifact against the pilot's 2.64°, and the share of windows moving by more than 10% is pooled over both
  cities and measured on cut integer widths (21.5% and 28.9%) where the pilot reported each city's angles.
- **The `PLAN-crop-clarity.md` snapshot is not verbatim.** The plan asked for a verbatim copy; the file holds an
  absolute local path, which committed files here must not, so that one path is replaced by `<RampNet>`. The
  provenance records both hashes and the substitution, and a gated test rebuilds the snapshot from the source.
- **The run was first 69 s**, over the plan's 60 s line for regenerating intervals in CI. Caching window
  widths (they depend only on rule, constant, sizing y and pano size) brought it to about 33 s (about 45 s once review 1's post-hoc checks were added) with every
  number unchanged, so CI regenerates every block.
- **The first draft of a reproduction test compared depressions after a round trip through pixels**, which
  differs in the last bit; the test now reads the depression off y as the v3 study does.
- **PR-B: the plan named a `labels_<arm>.csv` for every arm, and the control has none.** Its scores file's
  `labels_sha256` is that of RampNet's `analysis_out/tag_benchmark_86/hf_curbramp_labels.csv`, which the extract
  reads instead. The criteria record this, written before running; the six labels files agree on every test
  row's truth.
- **PR-B: the gate also checks the leak-free mAP**, beyond the plan, so that `pano_in_train` is shown to be read
  the way RampNet reads it. Written into the criteria before running.
- **PR-B: the first loader walked the arms in `provenance.json`'s order**, which is alphabetical because the file
  is written with sorted keys. The gate test, which asserts the plan's order, caught it; the loader now walks the
  plan's order and refuses an extract whose arm set differs.
- **PR-B: the first AP code took 3 min 44 s** for the tagger blocks (every threshold, a replicates × rows float
  matrix). Rewritten to visit only the thresholds that hold a positive, on a rows × replicates integer matrix, it
  takes 32 s, and every number of the tagger blocks agrees with the first version to 1e-12 (largest difference
  1.4e-15; `mutation_check/tagger_fast_ap_check.py`, output beside it). So CI regenerates the tagger blocks too.
- **Review 1 of PR-B found the tagger code above the leaf functions tested only through the artifact.** Its
  refusals (a logits, split or labels file that does not hash; labels files or arms that disagree; a test row on
  another pano in the cut input) had no test that handed them a bad input, and the strata, the leak-free cell,
  the bootstrap's clustering, the cross-entropy contrast and replicates, a cell's point and the census died only
  in the regeneration test. They now have synthetic tests, on a fake RampNet served in place of `git show`
  (`TestTheTaggerRefusals`, `TestTheTaggerStudyOnSyntheticInputs`); the reviewer's mutants and four more are in
  the mutation record. Two smaller changes from the same review: an interval that could not be computed now
  reads "undefined" rather than "includes 0" (no cell in the artifact is undefined, so no reading moved), and
  the mutation harness no longer counts an errored run as a kill (an unmutated copy must pass its selections
  first).
- **Review 2 of PR-B found that "every refusal" above was not yet true, and that the wiring above the cells
  was still pinned only by regeneration.** Eleven refusals of the builder and the loader, among them the
  arm-set check above and the loader's split hash, survived the reviewer's mutants: round 1 had handed a bad
  input to only some of them. The scored leak-free cell, what a stratum counts, and what `tagger_block` reports
  (the `all` stratum, the reading, the census over the split, the counts) died only in the regeneration test,
  because the fake RampNet's strata are too small to score a leak-free cell. Each now has a synthetic test
  (`TestTheTaggerRefusalsReview2`, `TestTheTaggerWiringOnSyntheticInputs`); the leak-free cell is scored on 180
  synthetic rows whose stratum's leak-free rows differ from both the stratum and the leak-free set, and a
  cell's cross-entropy point is checked beside its mAP point. The reviewer's 44 mutants and one more are in the
  mutation record. The harness now refuses a selector that collects no test (one used to print SURVIVED),
  reports an error with pytest's exit code, and removes its temporary directory on every exit. An interval
  with a NaN bound now reads "undefined" as well; none occurs in the artifact. Two slips of this round, both
  caught by the mutation run before it was recorded: the first synthetic data put a leak-free row on every pano,
  so a leak-free cell's pano count could not be told from its stratum's (S5 survived; leak-free is now whole
  panos), and a selector edit renamed one review-1 mutant's tests to a test that cannot kill it (R7 survived;
  restored).

## 9. Open questions and deferred follow-ups

| Follow-up | Unblocked by |
|---|---|
| v3-depth on the GSV gold | Fetching depth artifacts for the 70 GSV gold panos (network; São Paulo's are not on the pano store) |
| Why the rig-frame y sizes better | A per-pano check of ground slope against the rig pose, or the depth planes of those panos |
| A tilt arm on real PS clicks | More PS labels on gold panos |
| Tagger trained on v2, v3 and option A crops, three seeds; fov90 at native resolution and masked | GPU time |
| Whether the fixed-90° deficit is larger where v2 cuts wide (seeds 86 and 87 point opposite ways; not a pre-stated contrast) | Another seed pair, and a criterion written before reading it |
| A leak-free check of the tagger reading (v2's ≥ 70° leak-free cell has 9 and 7 positives on two of its tags) | More test labels on panos with no training label |
| A second judge, and whether 0.49 and the ×2.0 / ×3.0 split reproduce | A person |
| The raw blind-round exports | Jon, if they still exist |
| Extent gold for a fifth city and for other label types | An annotator |
| Whether a tilt-corrected run should treat detection-submitted labels differently (their points are pixel-true) | Jon |

## 10. Reproduce, and the tests that pin it

```bash
# From the committed extract only (about 90 s with the tagger blocks):
python reports/scripts/crop_sizing_consolidation.py study \
    --write reports/data/2026-11-22-crop-sizing-consolidation.json \
    --per-ramp reports/data/2026-11-22-crop-sizing-consolidation/per_ramp.csv.gz
python reports/scripts/crop_sizing_consolidation.py tables      # every table above
# The extract itself, from read-only checkouts:
python reports/scripts/crop_sizing_consolidation.py extract --rampnet <RampNet> --labeler <sidewalk-auto-labeler>
# PR-B. The study above includes the tagger blocks; this recomputes only them (about 32 s) into the artifact:
python reports/scripts/crop_sizing_consolidation.py tagger --write reports/data/2026-11-22-crop-sizing-consolidation.json
# The tagger extract, from a read-only RampNet checkout:
python reports/scripts/crop_sizing_consolidation.py tagger-extract --rampnet <RampNet>
```

`tests/test_crop_sizing_consolidation_report.py`: the study's logic on synthetic ramps (the tilt model against
T(b), the round trip, roll wrapping, the paired bootstrap on panos with unequal ramp counts, criteria 2 and 6,
the power step without apron fields); the extract and its hashes; the reproduction of the v2, v3 and RampNet
figures; the artifact regenerated from the committed inputs, intervals included; every figure's population;
and every table and number above against the artifact. For PR-B: tie-grouped AP on hand-worked tied cases
and against the long way, weighted AP equal to the AP of the expanded list, the float32 sigmoid's ties,
cross-entropy stable at ±1000, the `label_uid` assert and the 1,170-row collision count, one-to-one joins, the
rare-tag and leak-free rules, the strata edges, the 6 dp gate refusing before any stratum, the sha256 checks,
paired contrasts and the reading rule, on synthetic data; every refusal the extract builder and the loader raise,
each handed an input it must refuse, each stratum cut by its own rule, the bootstrap clustered by pano within city,
the leak-free cell confined to its stratum, the cross-entropy contrast and replicates, and the census, on a fake
RampNet; a scored leak-free cell on the stratum's leak-free rows, a stratum's counts, a cell's cross-entropy point,
and what the tagger block reports (the `all` stratum, the reading on v2, the census over the split, the counts),
on synthetic data and the fake RampNet; then the committed tagger extract, its hashes, counts and gate. Their mutation record:
`mutation_check/mutants_tagger.out.txt` (88 of 88 killed, each by a synthetic test).
Code change: none outside `reports/` and this report's test.
