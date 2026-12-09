# Criteria: the tagger re-analysis, PR-B of #186

Written 2026-12-08, before any figure by window stratum was computed, and committed on its own ahead of the
code that measures. It restates section 2.5 of the plan posted on
[#186](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/186) on 2026-11-22 (planner Fable
5.2, plan reviewer Opus 5.5) and adds the operational definitions the engineer (Opus 5.5) fixed before
running anything; the second kind is marked **[operational]**. Every criterion is **provisional** until Jon
confirms it (the plan's J3). PR-A's criteria are in
[`2026-11-22-issue-186-crop-sizing-consolidation-plan.md`](2026-11-22-issue-186-crop-sizing-consolidation-plan.md);
nothing here edits them.

PR-B is report-only and retrains nothing. No change to `CropRunner.py`, a default, a constant, a flag or
`crop_rule.json`.

## This criterion was written after its point estimates were seen

The plan says so, and it is repeated here because it caps what the result can say. The planner's pilot
(`reports/data/2026-11-22-crop-sizing-consolidation/pilot/probe_tagger.py`, output committed beside it)
printed fov25 / fov50 / fov90 mAP in four depression bands, from rounded probabilities and an AP without tie
grouping: fov90 lowest in the band 20-26.55 deg and above 26.55 deg. v2's 70-deg-and-wider stratum is
depression above 24.54 deg (`pilot/probe_strata.out.txt`), so it overlaps both. **The most this re-analysis
can support is "consistent with", worded as: _models trained at a fixed 90° score below fixed-25° models on
the labels where v2 cuts 70° or wider_.** It cannot say what a model trained on v2-, v3- or option A-sized
crops would score: each arm was trained on uniformly wide crops, fov90 has about a fifth of fov25's pixels
per degree at the 256 px input, and the tagger's crops are gnomonic and rendered with the viewer's tilt,
where CropRunner's are equirectangular 3:2. The resolution arms are the only offline handle on "context or
pixels". No tilt arm is possible: `cut_input.csv` has pitch and an empty roll column.

## What was known before this file

- **Seen by the planner and the plan reviewer** (2026-11-22, committed in PR-A's `pilot/`): the full-test mAPs
  from the logits (control 0.354457, fov25 0.349421, fov50 0.319403, fov90 0.280352); the pilot's four
  depression bands for fov25 / fov50 / fov90; the depressions where v2 and v3 reach 37.5 deg and 70 deg windows;
  the test set's v2 and v3 window percentiles and stratum shares (`probe_tagger.out.txt`).
- **Seen by the engineer before this file:** all of the above; the plan, PR #254 and its two reviews; RampNet's
  `docs/context_fov_86.md` sections 1 to 4 up to the paired-contrast table (full-test figures only: every arm's
  mAP and per-tag AP against the control and the viewport arm, and the status line's seed-to-seed differences of
  0.025 and 0.006 mAP); the full-test mAP in each committed `*_scores.json` of the eight arms used here
  (control 0.354457, fov25 0.349421, fov50 0.319403, fov90 0.280352, fov25 seed 87 0.324366, fov90 seed 87
  0.274062, fov25px57 0.322337, fov25px122 0.340993), fov25's leak-free mAP 0.36089 and its full-test AP on
  *steep*; and these structural counts, computed to write the definitions below: `cut_input.csv` has 10,853
  rows, all GSV, on pano heights 8192, 6656 and 1664; 1,045 `label_id` values recur across cities (1,170
  surplus rows) and `(city, label_id)` is unique; `split_common.csv` has 10,848 labels (8,666 train, 2,182
  test); every arm's predictions file matches its `pred_sha256` and its labels file its `labels_sha256`; the
  six label files agree on every test row's tags; 957 test rows are on a pano with no train label.
- **Not seen by anyone:** any figure by window stratum (v2 or v3), any interval, any cross-entropy, any
  leak-free figure below the full test set, any seed-87 or resolution-arm figure below the full test set.

## Operational definitions [operational]

### Inputs and identity

- RampNet `analysis_out/context_fov_86/`, read with `git show` at the clone's HEAD; the commit is recorded in
  the tagger extract's own `provenance.json` (PR-A's `provenance.json` and its gated rebuild are untouched).
- Arms (the plan's eight): `control` (the #178 control re-scored on the common test rows), `fov25`, `fov50`,
  `fov90` (seed 86), `fov25_s87`, `fov90_s87` (seed 87), `fov25px57`, `fov25px122` (the resolution arms).
  For each, the logits file named by its `*_scores.json` (`pred_file`) and the labels file whose sha256 is that
  file's `labels_sha256`: `labels_<arm>.csv` for the label-centred arms (the seed-87 arms share their seed-86
  arm's), and RampNet's `analysis_out/tag_benchmark_86/hf_curbramp_labels.csv` for the control, which has no
  `labels_control.csv`. The extract refuses an arm whose predictions or labels do not hash to those values.
- A label is `label_uid = city + ":" + label_id`, asserted unique wherever it is built. Every join is one to
  one on its key and refuses a duplicate on either side or an unmatched row (the plan's
  `validate="one_to_one"`; this script uses no pandas). Predictions join their labels file on `filename`;
  arms join each other on `label_uid`; no join is ever on `label_id` alone.
- The test rows are the 2,182 rows of each predictions file. The six label files must agree on each test row's
  tags; the study refuses otherwise. The leak-free subset is the test rows RampNet's `*_per_label.csv` marks
  `pano_in_train` False (their pano carries no train label); every arm's file must agree.

### Scores and the gate

- Score: a float32 sigmoid of the committed logit (`1 / (1 + exp(-z))` in float32), as RampNet's
  `score_probs` computes it. AP: scikit-learn's average precision, tied scores grouped (precision and recall
  at each distinct threshold, sum of recall step times precision), as RampNet's `tagger_metrics` calls it.
  mAP: mean AP over the included tags. The tag set is RampNet's `FIXED_TAGS` (eight tags; *parallel-lines*
  and *tactile-warning* are never scored).
- **Gate, before any stratum is read:** for every arm, the full-test mAP and the leak-free mAP over the eight
  tags, rounded to 6 decimals, equal the arm's `*_scores.json` (`subsets.full.fixed_tags.mAP`,
  `subsets.leak_free.fixed_tags.mAP`). The study raises and computes nothing by stratum if any arm misses. (The
  plan names the full-test mAP; the leak-free mAP is added because it is the check that `pano_in_train` was
  read the way RampNet reads it.)
- Secondary metric: mean binary cross-entropy from the logit, `max(z, 0) - y*z + log1p(exp(-|z|))` in float64,
  averaged over the stratum's rows and its included tags. Lower is better. It is reported, never read as a
  verdict.

### Windows and strata

- Each rule's window is `CropRunner.crop_window_fov_deg(pano_y, pano_height, rule)` at the label's stored
  `pano_y` (`cut_input.csv`), for v2 (default, ×2.5) and v3 (5.8 m, shipped). Strata by that window: below
  37.5 deg, 37.5 deg to below 70 deg, 70 deg and wider; plus all test rows.
- Window census: for each rule, the window p10 / p50 / p90 (nearest rank) and the count and share in each
  stratum, over the 10,848 labels of `split_common.csv` and over the 2,182 test labels.
- Rare-tag rule: in a stratum, a tag with fewer than 10 positives is left out of that stratum's mAP and
  cross-entropy, and listed. The included set is fixed on the stratum's rows, and every bootstrap replicate
  averages the same tags.
- Leak-free cells: the stratum's leak-free rows, scored only if every tag included in the stratum keeps 10
  positives there; otherwise the cell is empty, and its n and the short tags are printed.

### Contrasts and intervals

- Contrasts, each first minus second on the same rows, for mAP and cross-entropy: fov50 − fov25 and
  fov90 − fov25 (seed 86); fov90_s87 − fov25_s87 (seed 87); fov25px57 − fov90 and fov25px122 − fov50 (the
  resolution arms against the arm with the same pixels per degree). Each arm's own mAP and cross-entropy per
  stratum are reported beside them, the control's included, as description.
- Bootstrap: panos resampled within each city, as many as the city has, with replacement, every test row of a
  drawn pano taken as many times as the pano was drawn (PR-A's `pano_bootstrap_weights`); B = 2000,
  `random.Random(1865)`; the same replicates for every arm, stratum and subset, so every contrast is paired. The
  interval is the nearest-rank 2.5th and 97.5th percentile. A replicate in which an included tag has no
  positive (its AP undefined) is dropped from that interval and the count recorded. RampNet's own contrasts
  resample panos across the whole test set (1,000 draws, numpy seed 86), so these intervals are not expected
  to equal RampNet's.
- Reading: a contrast's interval is "below 0", "above 0" or "includes 0". The plan's sentence is reported as
  **consistent with the data** when, in v2's 70-deg-and-wider stratum, the seed-86 fov90 − fov25 mAP interval is
  below 0; otherwise as **not supported on this test set**. The seed-87 contrast in the same stratum is read
  beside it with the same rule and reported as agreeing or not; it does not change the first reading. Every
  other cell is description, read only with those three words. No sentence says what a model trained on
  rule-sized crops would score.
- Not done: pooling predictions from different arms into one ranking to emulate a rule.

## What a later number cannot change

If a number seen after this commit makes a definition look wrong, the definition is not edited: the report
records it under its deviations and wrong turns, with what was seen and when.
