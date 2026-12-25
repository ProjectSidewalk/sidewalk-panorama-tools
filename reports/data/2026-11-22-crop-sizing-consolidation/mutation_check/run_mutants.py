"""Mutation checks for tests/test_crop_sizing_consolidation_report.py (#186). Each mutant is a copy of the study
script with one textual change, written to a temporary directory placed first on PYTHONPATH, so the test imports
it instead of the real one; the checkout is never edited. A mutant is killed when the named tests fail.

    python reports/data/2026-11-22-crop-sizing-consolidation/mutation_check/run_mutants.py .
    python reports/data/2026-11-22-crop-sizing-consolidation/mutation_check/run_mutants.py . tagger

The second form runs only the tagger mutants, PR-B's re-analysis (2026-12-08; output: mutants_tagger.out.txt):
T (written with the code), R (review 1), and N, S, L, G8a and V1 (review 2). The first runs the PR-A set, whose
2026-11-22 output is mutants.out.txt. Every tagger mutant is run against the synthetic tagger tests only (the
classes and function named in SYNTHETIC: the TestTaggerLogic logic tests and the fake-RampNet tests), never the
committed extract or the regeneration test, so a kill is a synthetic test's. Before any mutant, every selector must
collect a test and the unmutated copy must pass them all; an ERROR is never a kill.

Output of the 2026-11-22 run: mutants.out.txt beside this file. M13 was first written as `max(..., key=-abs(...))`,
which returns the FIRST of tied items just as `min` does, so it was an equivalent mutant and survived; it is now
written as a scan in reverse order, which is the real "last on a tie".
"""
import os
import shutil
import subprocess
import sys
import tempfile

WT = os.path.abspath(sys.argv[1])
WORK = tempfile.mkdtemp(prefix='mutants-186-')
SRC = os.path.join(WT, 'reports', 'scripts', 'crop_sizing_consolidation.py')
TEST = 'tests/test_crop_sizing_consolidation_report.py'

MUTANTS = [
    ('M1 pitch and roll swapped', "s * ramp['pitch'], s * float(pano_pose.wrap_deg(ramp['roll']))",
     "s * float(pano_pose.wrap_deg(ramp['roll'])), s * ramp['pitch']", 'T_b_below'),
    ('M2 tilt sign flipped', 's = sign * multiplier * beta', 's = -sign * multiplier * beta', 'T_b_below'),
    ('M3 roll not wrapped', "s * float(pano_pose.wrap_deg(ramp['roll']))", "s * float(ramp['roll'])",
     'roll_is_wrapped'),
    ('M4 every configuration sized at r.y', "    if config in ('S-grav', 'Off'):\n        return [modelled_stored_point(r, beta, multiplier=multiplier)[1] for r in ramps]",
     "    if config in ('S-grav', 'Off'):\n        return [r['y'] for r in ramps]", 'sizing_at_g_changes'),
    ('M5 Off sized at r.y', "    if config == 'S-rig':\n        return [r['y'] for r in ramps]",
     "    if config in ('S-rig', 'Off'):\n        return [r['y'] for r in ramps]", 'identical_size_metrics'),
    ('M6 bootstrap resamples ramps', "cols.setdefault((r['city'], r['pano_id']), []).append(j)",
     "cols.setdefault((r['city'], '%s#%d' % (r['pano_id'], j)), []).append(j)", 'resamples_panos'),
    ('M7 only the first ramp of a drawn pano counted', 'W[b, cols[(city, pano_id)]] = count',
     'W[b, cols[(city, pano_id)][0]] = count', 'resamples_panos'),
    ('M8 criterion 2 ignores the cities', 'if favours_first and agree(True) >= min_agree:',
     'if favours_first and agree(True) >= 0:', 'criterion_2'),
    ('M9 a city at 0 agrees', "((c < 0) if want_negative else (c > 0))", "((c <= 0) if want_negative else (c >= 0))",
     'criterion_2'),
    ('M10 percentile rank floored', 'k = np.rint(q / 100.0 * (total - 1))', 'k = np.floor(q / 100.0 * (total - 1))',
     'expanded_list'),
    ('M11 sd with ddof 0', 'var = (W * (x[None, :] - mean[:, None]) ** 2).sum(1) / (total - 1)',
     'var = (W * (x[None, :] - mean[:, None]) ** 2).sum(1) / total', 'unit_weights'),
    ('M12 leave-one-out keeps the held-out city', "others = [r for r in ramps if r['city'] != held_out]",
     'others = list(ramps)', 'other_cities_only'),
    ('M13 last grid value on a tie', 'return grid[min(range(len(grid)), key=lambda i: abs(p50s[i] - target))]',
     'return grid[min(reversed(range(len(grid))), key=lambda i: abs(p50s[i] - target))]', 'first_on_a_tie'),
    ('M14 power reads the gold apron', "apron = (grav_w if truth == 'g' else rig_w) * fill0 * np.exp(sigma * z)",
     "apron = np.array([r['box_w'] for r in ramps])", 'without_apron_extents'),
    ('M15 tilt verdict ignores a contrary metric', "if 'first' in verdicts and 'second' not in verdicts:",
     "if 'first' in verdicts:", 'combines_the_two_metrics'),
    ('M16 v2 scale ignored', "deg = CropRunner.elevation_px_to_deg(CropRunner.predict_crop_size(size_y, pano_h) * k, pano_h)",
     "deg = CropRunner.elevation_px_to_deg(CropRunner.predict_crop_size(size_y, pano_h) * 2.5, pano_h)",
     'scale_multiplies'),
    ('M17 geo-v1.5 near clamp 1 m', 'GEO_D_MIN_M, GEO_D_MAX_M = 2.0, 40.0', 'GEO_D_MIN_M, GEO_D_MAX_M = 1.0, 40.0',
     'square_rules'),
    ('M18 square window not shifted at the pole', 'top = max(0, min(ideal_top, pano_h - size))', 'top = ideal_top',
     'square_window'),
    ('M19 S-grav centred on g', "centre = modelled_stored_point(r, beta, multiplier=multiplier) if config == 'Off' else None",
     "centre = modelled_stored_point(r, beta, multiplier=multiplier) if config in ('Off', 'S-grav') else None",
     'centres_on_the_modelled_point'),
    # Review 1 of PR #254 (finding 6): the reviewer's 17 mutants, each strings adapted to the helpers the fix round
    # factored out, each run against SYNTHETIC tests only (never TestTheArtifactRegenerates). Before the fix round
    # N1, N1b, N2, N2b and N21 survived the whole file, and N3-N5, N7-N9, N11, N16, N20 and N22 died only to the
    # regeneration test.
    ('N1 tilt arm needs one GSV city', 'metrics=TILT_METRICS, min_agree=2):', 'metrics=TILT_METRICS, min_agree=1):',
     'need_both_gsv'),
    ('N1b tilt arm ignores the cities', 'metrics=TILT_METRICS, min_agree=2):', 'metrics=TILT_METRICS, min_agree=0):',
     'need_both_gsv'),
    ('N2 criterion 2 two of four at the call site', "list(cities.values()), better, 3)",
     "list(cities.values()), better, 2)", 'three_of_four'),
    ('N2b criterion 2 four of four at the call site', "list(cities.values()), better, 3)",
     "list(cities.values()), better, 4)", 'three_of_four'),
    ('N3 holds if any fold agrees', 'return all(d is not None and d != 0 and (d > 0) == (pooled > 0)',
     'return any(d is not None and d != 0 and (d > 0) == (pooled > 0)', 'boundaries or three_of_four'),
    ('N4 folds read at the band-centre constants',
     "pair_constants[held] = {'v2': pm_v2, 'v3': rows['v3_match_v2'], 'A': rows['A_match_v2']}",
     "pair_constants[held] = {'v2': pm_v2, 'v3': rows['v3_band'], 'A': rows['A_band']}", 'reads_its_rows'),
    ('N5 floor read on the lower end', 'return clearing_interval[1] is not None and clearing_interval[1] < CLEARING_FLOOR',
     'return clearing_interval[0] is not None and clearing_interval[0] < CLEARING_FLOOR', 'boundaries'),
    ('N6 power truth drawn at r.y', "apron = (grav_w if truth == 'g' else rig_w) * fill0",
     "apron = (rig_w if truth == 'g' else rig_w) * fill0", 'power_rises or truth_can_be'),
    ('N7 power verdict needs one city', 'DISCRIMINATING[metric], len(cities))', 'DISCRIMINATING[metric], 1)',
     'need_both_gsv'),
    ('N8 S-neg not negated', 'return [modelled_stored_point(r, beta, sign=-1.0, multiplier=multiplier)[1] for r in ramps]',
     'return [modelled_stored_point(r, beta, sign=1.0, multiplier=multiplier)[1] for r in ramps]', 's_neg_is'),
    ('N9 weighted R2 drops the weights from sxx',
     'sxy, sxx, syy = (W * dx * dy).sum(1), (W * dx * dx).sum(1), (W * dy * dy).sum(1)',
     'sxy, sxx, syy = (W * dx * dy).sum(1), (dx * dx).sum(1) * W.mean(1), (W * dy * dy).sum(1)', 'with_counts'),
    ('N11 criterion 6 compares S-rig minus S-grav', "main = compare_configs(gsv_ramps, W_gsv, boxes['S-grav'], boxes['S-rig'])",
     "main = compare_configs(gsv_ramps, W_gsv, boxes['S-rig'], boxes['S-grav'])", 'follow_g_y'),
    ('N16 replicate target is the pooled p50', '    targets_v2 = weighted_percentile(v2_fills, W, 50)\n    targets_band',
     '    targets_v2 = np.full(len(W), v2_fill_p50(ramps))\n    targets_band', 'own_v2_p50'),
    ('N18 report tables name the losing side',
     "return {'first': '%s better' % first, 'second': '%s better' % second}.get(verdict, 'not distinguishable')",
     "return {'first': '%s better' % second, 'second': '%s better' % first}.get(verdict, 'not distinguishable')",
     'every_table'),
    ('N20 MDE takes the largest multiplier', "'mde_multiplier': min(reached) if reached else None",
     "'mde_multiplier': max(reached) if reached else None", 'smallest_multiplier'),
    ('N21 per city needs only the provider difference',
     "return bool(band_block['mapillary_minus_gsv']['differs'] and band_block['annapolis_minus_richmond']['differs'])",
     "return bool(band_block['mapillary_minus_gsv']['differs'] or band_block['annapolis_minus_richmond']['differs'])",
     'boundaries'),
    ('N22 in band reads only the lower edge', 'return BAND[0] <= fill_p50 <= BAND[1]', 'return BAND[0] <= fill_p50',
     'boundaries'),
]

TAGGER_MUTANTS = [
    ('T1 ties not grouped', "new_group = np.r_[False, ordered[1:] != ordered[:-1]]",
     "new_group = np.r_[False, np.ones(n - 1, dtype=bool)]", 'groups_tied or long_way'),
    ('T2 the score is a float64 sigmoid',
     "return (np.float32(1.0) / (np.float32(1.0) + np.exp(-z, dtype=np.float32))).astype(np.float32).astype(float)",
     "return 1.0 / (1.0 + np.exp(-z.astype(float)))", 'float32_sigmoid'),
    ('T3 cross-entropy through log(sigmoid)', "return np.maximum(z, 0.0) - z * y + np.log1p(np.exp(-np.abs(z)))",
     "return -(y * np.log(1 / (1 + np.exp(-z))) + (1 - y) * np.log(1 - 1 / (1 + np.exp(-z))))",
     'stable_at_extreme'),
    ('T4 rare-tag rule needs more than 10', "if p >= TAGGER_MIN_POSITIVES]", "if p > TAGGER_MIN_POSITIVES]",
     'rare_tag'),
    ('T5 gate at 4 dp', "'matches': round(mine, 6) == committed", "'matches': round(mine, 4) == round(committed, 4)",
     'gate_refuses'),
    ('T6 gate skips the leak-free mAP', "for name, mask in (('full', every), ('leak_free', data['leak_free'])):",
     "for name, mask in (('full', every),):", 'gate_refuses'),
    ('T7 label_uid is label_id alone', "return '%s:%s' % (city, label_id)", "return '%s' % (label_id,)",
     'label_uid_is'),
    ('T8 join keeps a duplicate key', "            if row[key] in out:\n                raise",
     "            if False:\n                raise", 'one_to_one_join'),
    ('T9 join drops an unmatched row', "    if missing:\n        raise", "    if False:\n        raise",
     'one_to_one_join'),
    ('T10 contrast is second minus first', "'mAP': _stat(a[0] - b[0], a[1] - b[1], reading=True),",
     "'mAP': _stat(b[0] - a[0], b[1] - a[1], reading=True),", 'unit_weights_is_the_point'),
    ('T11 each arm on its own replicates', "rep_aps = np.array([_ap_columns(Y[:, c], probs[:, c], Wt) for c in cols])",
     "rep_aps = np.array([_ap_columns(Y[:, c], probs[:, c], Wt[:, np.random.permutation(Wt.shape[1])]) "
     "for c in cols])", 'paired_on_the_same'),
    ('T12 a short leak-free cell is scored anyway', "    if not short:\n        out.update(tagger_cell(",
     "    if True:\n        out.update(tagger_cell(", 'leak_free_cell_is_empty'),
    ('T13 the sentence read on v3', "cell = rules['v2']['strata'][TAGGER_STRATA[-1][0]]['contrasts']",
     "cell = rules['v3']['strata'][TAGGER_STRATA[-1][0]]['contrasts']", 'plan_sentence'),
    ('T14 the sentence read on seed 87', "'result': 'consistent with the data' if seed86 == 'below 0'",
     "'result': 'consistent with the data' if seed87 == 'below 0'", 'plan_sentence'),
    ('T15 an interval ending at 0 reads below 0', "    if hi < 0:\n        return 'below 0'",
     "    if hi <= 0:\n        return 'below 0'", 'interval_reading'),
    ('T16 strata closed on the upper edge', "(windows >= lo) & (windows < hi)", "(windows > lo) & (windows <= hi)",
     'strata_edges'),
    ('T17 every window sized by v2', "pano_height']), sizing_rule=rule)", "pano_height']), sizing_rule='v2')",
     'window_is_croprunners'),
    ('T18 no gate before the strata', "    gate = tagger_gate(data)\n", "    gate = {}\n", 'gate_first'),
    ('T19 weighted AP ignores the weights on positives',
     "tp = np.cumsum(Wo[positives], axis=0)[last].astype(float)",
     "tp = np.cumsum(np.ones_like(Wo[positives]), axis=0)[last].astype(float)", 'expanded_list'),
    ('T20 cross-entropy over every tag', "row_bce = stable_bce(data['arms'][arm]['logits'][rows][:, cols], Y[:, cols])",
     "row_bce = stable_bce(data['arms'][arm]['logits'][rows], Y)", 'averages_rows'),
    ('T21 sha256 not checked', "    if got != expected:\n        raise", "    if False:\n        raise",
     'sha256_check'),
    ('T22 AP with no positive is 0', "        return np.full(n_rep, np.nan)\n", "        return np.zeros(n_rep)\n",
     'no_positive'),
    # Review 1 of PR-B: the reviewer's mutants (strings as the reviewer wrote them; R13 adapted to nit 1's
    # 'undefined'). Before fix round 1, R3, R4, R12 and R14 survived the whole file and R1, R2, R5, R6, R8, R9,
    # R10, R11, R15 and R16 died only in the regeneration test. Each now dies in a synthetic test.
    ('R1 leak-free cell ignores the stratum',
     "lf = np.asarray(mask, dtype=bool) & np.asarray(data['leak_free'], dtype=bool)",
     "lf = np.asarray(data['leak_free'], dtype=bool)", 'leak_free_cell_counts_only'),
    ('R2 a stratum scores every tag, rare ones too',
     "        out.update(tagger_cell(data, mask, W, tags))\n",
     "        out.update(tagger_cell(data, mask, W, [t for t in data['tags'] if out['positives'][t] > 0]))\n",
     'scores_only_its_included_tags'),
    ('R3 load_tagger skips the logits sha256',
     "        check_sha256('%s predictions' % arm, raw, scores['pred_sha256'])\n        check_sha256('split_common.csv (%s)' % arm, split_raw",
     "        pass\n        check_sha256('split_common.csv (%s)' % arm, split_raw", 'loader_refuses_logits'),
    ('R4 load_tagger accepts arms that disagree on truth',
     "            raise ValueError(\"%s: its test rows, truth or leak-free flags differ from %s's\" % (arm, first[0]))",
     "            pass", 'loader_refuses_arms_that_disagree'),
    ('R5 tagger bootstrap ignores the city',
     "W = pano_bootstrap_weights([{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])],",
     "W = pano_bootstrap_weights([{'city': 'x', 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])],",
     'resamples_panos_within_city'),
    ('R6 tagger bootstrap resamples labels, not panos',
     "W = pano_bootstrap_weights([{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])],",
     "W = pano_bootstrap_weights([{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['uids'])],",
     'resamples_panos_within_city'),
    ('R7 leak-free flag inverted', "np.array([t['pano_in_train'] == 'False' for t in truth]))",
     "np.array([t['pano_in_train'] == 'True' for t in truth]))", 'fake_extract_builds_and_loads'),
    ('R8 census p10 is p25', "out[rule] = {'window_deg_p10': pct(values, 10),",
     "out[rule] = {'window_deg_p10': pct(values, 25),", 'census_is_nearest_rank'),
    ('R9 v3 strata cut by v2 windows', "masks = tagger_stratum_masks(tagger_windows(data['test_cut'], rule))",
     "masks = tagger_stratum_masks(tagger_windows(data['test_cut'], 'v2'))", 'cuts_its_own_strata'),
    ('R10 cross-entropy replicates unweighted',
     "bce_reps = np.where(total > 0, (row_bce @ Wt) / np.where(total > 0, total, 1.0), np.nan)",
     "bce_reps = np.where(total > 0, (row_bce @ (Wt > 0)) / np.maximum((Wt > 0).sum(axis=0), 1), np.nan)",
     'expanded_list'),
    ('R11 cross-entropy contrast is second minus first',
     "'bce': _stat(a[2] - b[2], a[3] - b[3], reading=True)}", "'bce': _stat(b[2] - a[2], b[3] - a[3], reading=True)}",
     'unit_weights_is_the_point'),
    ('R12 test rows not checked against cut_input pano',
     "    if any(t['pano_id'] != c['pano_id'] or t['city'] != c['city'] for t, c in cut_pairs):\n        raise",
     "    if False:\n        raise", 'another_pano_in_cut_input'),
    ('R13 an undefined interval reads below 0',
     "math.isfinite(hi)):\n        return 'undefined'", "math.isfinite(hi)):\n        return 'below 0'",
     'interval_reading or plan_sentence'),
    ('R14 extract skips the labels-file hash match (any labels file)',
     "labels_path = next((p for p in TAGGER_LABEL_FILES if _sha256(read(p)) == scores['labels_sha256']), None)",
     "labels_path = next((p for p in TAGGER_LABEL_FILES if arm.split('_')[0] in p), TAGGER_LABEL_FILES[0])",
     'labels_hash_matches_no_file'),
    ('R15 stratum census share over the wrong n',
     "{name: {'n': int(m.sum()), 'share': num(m.sum() / len(rows))} for name, m in masks.items()}",
     "{name: {'n': int(m.sum()), 'share': num(m.sum() / (len(rows) + 1))} for name, m in masks.items()}",
     'census_is_nearest_rank'),
    ('R16 the point mAP of a cell is the replicate mean',
     "values[arm] = (float(np.mean(point_aps)), rep_aps.mean(axis=0), float(row_bce.mean()), bce_reps)",
     "values[arm] = (float(np.nanmean(rep_aps.mean(axis=0))), rep_aps.mean(axis=0), float(row_bce.mean()), bce_reps)",
     'point_is_the_unweighted_one'),
    ('R17 one arm on replicates shifted by one', "'mAP': _stat(a[0] - b[0], a[1] - b[1], reading=True),",
     "'mAP': _stat(a[0] - b[0], a[1] - np.roll(b[1], 1), reading=True),", 'paired_on_the_same'),
    # Fix round 1: the builder's other refusals.
    ('R18 builder skips the logits sha256',
     "        pred_raw = read(TAGGER_SRC + scores['pred_file'])\n        check_sha256('%s predictions' % arm, pred_raw, scores['pred_sha256'])\n",
     "        pred_raw = read(TAGGER_SRC + scores['pred_file'])\n", 'builder_refuses_logits'),
    ('R19 builder skips the split sha256',
     "        check_sha256('split_common.csv (%s)' % arm, split_raw, scores['split_csv_sha256'])\n        labels_path",
     "        labels_path", 'builder_refuses_a_split'),
    ('R20 builder accepts labels files that disagree',
     "                raise ValueError('the labels files disagree on the truth of %s' % r['label_uid'])",
     "                pass", 'disagree_on_a_truth'),
    ('R21 builder accepts a per-label row for another label',
     "            if lab['label_uid'] != uid or (flag['city'], flag['label_id']) != (lab['city'], lab['label_id']):",
     "            if lab['label_uid'] != uid:", 'per_label_row_for_another'),
    # Review 2 of PR-B (2026-12-09): the reviewer's mutants, their text verbatim from its harness. N: refusals
    # of the builder and the loader; S: the wiring of tagger_stratum, the leak-free cell, tagger_cell and
    # tagger_block; L: cross-city keys; G8a: the cross-entropy point (agy finding 9). V1: agy finding 1.
    ('N1 builder: per-label file may have extra rows',
     "'filename',\n                                     right_complete=True)",
     "'filename')", 'not_the_predictions_rows'),
    ('N2 loader: truth rows may be extra',
     "'filename', right_complete=True),\n                       key=lambda p: p[1]['label_uid'])",
     "'filename'),\n                       key=lambda p: p[1]['label_uid'])", 'truth_row_no_prediction_matches'),
    ('N3 loader: pano_in_train not checked to be True/False',
     "if any(t['pano_in_train'] not in ('True', 'False') for t in truth):",
     'if False:', 'pano_in_train_that_is_not_true'),
    ('N4 loader: the extract may hold other arms',
     "if set(provenance['arms']) != set(TAGGER_ARMS):",
     'if False:', 'another_arm_set'),
    ('N5 loader: a truth row label_uid not city:label_id',
     "if any(t['label_uid'] != label_uid(t['city'], t['label_id']) for t in truth):",
     'if False:', 'label_uid_that_is_not_city'),
    ('N6 loader: split sha256 not checked',
     "        check_sha256('split_common.csv (%s)' % arm, split_raw, scores['split_csv_sha256'])\n        preds = ",
     '        preds = ', 'split_that_does_not_hash'),
    ('N7 loader: a blank pano_id allowed',
     "if '' in data['pano_id']:",
     'if False:', 'test_row_with_no_pano'),
    ('N8 loader: arms may cover other uids',
     'elif state[0] != first[1][0] or not np.array_equal(state[1], first[1][1]) or \\',
     'elif not np.array_equal(state[1], first[1][1]) or \\', 'cover_other_labels'),
    ('N9 loader: city of test row vs cut_input not compared',
     "if any(t['pano_id'] != c['pano_id'] or t['city'] != c['city'] for t, c in cut_pairs):",
     "if any(t['pano_id'] != c['pano_id'] for t, c in cut_pairs):", 'another_city_in_cut_input'),
    ('N10 builder: label_uid of a labels row not checked against city:label_id',
     "            if lab['label_uid'] != uid or (flag['city'], flag['label_id']) != (lab['city'], lab['label_id']):",
     "            if (flag['city'], flag['label_id']) != (lab['city'], lab['label_id']):", 'uid_is_not_its_city_and_label_id'),
    ('N11 builder: arms sharing a labels file may disagree on its rows',
     '        if truth.setdefault(labels_path, rows) != rows:',
     '        if False:', 'share_a_labels_file_and_disagree'),
    ('N12 builder: labels files compared without pano_in_train',
     "by_uid.setdefault(r['label_uid'], [r[t] for t in TAGGER_ALL_TAGS + ('pano_in_train',)]) != \\\n                    [r[t] for t in TAGGER_ALL_TAGS + ('pano_in_train',)]:",
     "by_uid.setdefault(r['label_uid'], [r[t] for t in TAGGER_ALL_TAGS]) != \\\n                    [r[t] for t in TAGGER_ALL_TAGS]:", 'disagree_on_pano_in_train'),
    ('N13 builder: per-label row city not compared',
     "(flag['city'], flag['label_id']) != (lab['city'], lab['label_id'])",
     "flag['label_id'] != lab['label_id']", 'per_label_row_for_another'),
    ('S1 stratum n_panos over every row',
     "out = {'n': int(mask.sum()), 'n_panos': _n_panos(data, mask),",
     "out = {'n': int(mask.sum()), 'n_panos': _n_panos(data, np.ones(len(mask), bool)),", 'stratum_counts_its_own_rows'),
    ('S2 stratum positives over every row',
     "'positives': {t: int(data['Y'][mask, c].sum()) for t, c in zip(data['tags'], _tag_columns(data, data['tags']))},",
     "'positives': {t: int(data['Y'][:, c].sum()) for t, c in zip(data['tags'], _tag_columns(data, data['tags']))},", 'stratum_counts_its_own_rows'),
    ('S3 stratum window_deg swapped',
     "out['window_deg'] = [window_deg[0], window_deg[1] if math.isfinite(window_deg[1]) else None]",
     "out['window_deg'] = [window_deg[1] if math.isfinite(window_deg[1]) else None, window_deg[0]]", 'stratum_counts_its_own_rows'),
    ('S4 leak-free short is <= the cutoff',
     'short = {t: p for t, p in positives.items() if p < TAGGER_MIN_POSITIVES}',
     'short = {t: p for t, p in positives.items() if p <= TAGGER_MIN_POSITIVES}', 'counts_only_the_strata_rows'),
    ('S5 leak-free n_panos over the stratum',
     "out = {'n': int(lf.sum()), 'n_panos': _n_panos(data, lf),",
     "out = {'n': int(lf.sum()), 'n_panos': _n_panos(data, mask),", 'scored_leak_free_cell'),
    ('S6 leak-free cell SCORED on the stratum rows (all, not leak-free)',
     '        out.update(tagger_cell(data, lf, W, tags, contrasts, arms))',
     '        out.update(tagger_cell(data, mask, W, tags, contrasts, arms))', 'scored_leak_free_cell'),
    ('S7 leak-free cell scored on every leak-free row (stratum ignored in the scoring only)',
     '        out.update(tagger_cell(data, lf, W, tags, contrasts, arms))',
     "        out.update(tagger_cell(data, np.asarray(data['leak_free'], dtype=bool), W, tags, contrasts, arms))", 'scored_leak_free_cell'),
    ('S8 stratum hands every row to the leak-free cell',
     "        out['leak_free'] = tagger_leak_free_cell(data, mask, W, tags)",
     "        out['leak_free'] = tagger_leak_free_cell(data, np.ones(len(mask), bool), W, tags)", 'scored_leak_free_cell'),
    ('S9 stratum scores every tag',
     '        out.update(tagger_cell(data, mask, W, tags))\n',
     "        out.update(tagger_cell(data, mask, W, list(data['tags'])))\n", 'scores_only_its_included_tags'),
    ('S10 stratum leak-free cell over every tag',
     "        out['leak_free'] = tagger_leak_free_cell(data, mask, W, tags)",
     "        out['leak_free'] = tagger_leak_free_cell(data, mask, W, list(data['tags']))", 'scores_only_its_included_tags'),
    ('S11 block n_panos is n labels',
     "'n_test': n, 'n_panos': _n_panos(data, np.ones(n, bool)),",
     "'n_test': n, 'n_panos': n,", 'block_reports_its_own_data'),
    ('S12 block n_leak_free counts every row',
     "'n_leak_free': int(data['leak_free'].sum()),",
     "'n_leak_free': n,", 'block_reports_its_own_data'),
    ('S13 block counts cities twice',
     'cities[c] = cities.get(c, 0) + 1',
     'cities[c] = cities.get(c, 0) + 2', 'block_reports_its_own_data'),
    ('S14 block seed',
     'n_boot, TAGGER_BOOT_SEED)\n    rules = {}',
     'n_boot, TAGGER_BOOT_SEED + 1)\n    rules = {}', 'resamples_panos_within_city'),
    ('S15 block `all` scored on the first stratum rows',
     "        'all': tagger_stratum(data, np.ones(n, bool), W),",
     "        'all': tagger_stratum(data, np.arange(n) < n // 2, W),", 'block_reports_its_own_data'),
    ('S16 block reading read on v3',
     "        'reading': tagger_reading(rules),",
     "        'reading': tagger_reading({'v2': rules['v3']}),", 'block_reports_its_own_data'),
    ('S17 block census_all uses the test rows',
     "'tagger_census_all': tagger_census(data['split_cut']),",
     "'tagger_census_all': tagger_census(data['test_cut']),", 'block_reports_its_own_data'),
    ('S18 block census_test uses the split',
     "'tagger_census_test': tagger_census(data['test_cut'])}",
     "'tagger_census_test': tagger_census(data['split_cut'])}", 'block_reports_its_own_data'),
    ('S19 block gate not first',
     "    data = load_tagger(tagger_dir)\n    gate = tagger_gate(data)\n    n = len(data['uids'])",
     "    data = load_tagger(tagger_dir)\n    gate = {}\n    n = len(data['uids'])", 'gate_first'),
    ('S20 reading cell is the first stratum',
     "cell = rules['v2']['strata'][TAGGER_STRATA[-1][0]]['contrasts']",
     "cell = rules['v2']['strata'][TAGGER_STRATA[0][0]]['contrasts']", 'read_on_v2s_widest'),
    ('S21 census p90 is p75',
     "'window_deg_p90': pct(values, 90),",
     "'window_deg_p90': pct(values, 75),", 'nearest_rank_and_shares'),
    ('S22 census n is rows plus one',
     "out = {'n': len(rows)}\n    for rule in TAGGER_RULES:",
     "out = {'n': len(rows) + 1}\n    for rule in TAGGER_RULES:", 'nearest_rank_and_shares'),
    ('S23 cell: unit weight point uses the replicates mask (nanmean of unit reps)',
     'point_aps = [float(_ap_columns(Y[:, c], probs[:, c], unit)[0]) for c in cols]',
     'point_aps = [float(np.nanmean(_ap_columns(Y[:, c], probs[:, c], Wt))) for c in cols]', 'unweighted_one'),
    ('S24 cell: bce interval from the point twice',
     "'bce': _stat(values[arm][2], values[arm][3]),",
     "'bce': _stat(values[arm][2], np.full(len(values[arm][3]), values[arm][2])),", 'mean_over_its_expanded_list'),
    ('S25 cell: per-tag ap order reversed',
     "'ap': {t: num(a) for t, a in zip(tags, point_aps)}}",
     "'ap': {t: num(a) for t, a in zip(tags, reversed(point_aps))}}", 'each_tags_ap_is_its_own'),
    ('S26 cell: arms default ignores `arms` argument',
     "arms = list(arms or data['arms'])",
     "arms = list(data['arms'])", 'keeps_only_the_arms'),
    ('L1 builder: cross-file truth agreement keyed by label_id alone',
     "by_uid.setdefault(r['label_uid'], [r[t] for t in TAGGER_ALL_TAGS + ('pano_in_train',)]) != \\\n                    [r[t] for t in TAGGER_ALL_TAGS + ('pano_in_train',)]:",
     "by_uid.setdefault(r['label_id'], [r[t] for t in TAGGER_ALL_TAGS + ('pano_in_train',)]) != \\\n                    [r[t] for t in TAGGER_ALL_TAGS + ('pano_in_train',)]:", 'recur_across_cities'),
    ('L2 loader: arms ordered by label_id',
     "key=lambda p: p[1]['label_uid'])",
     "key=lambda p: int(p[1]['label_id']))", 'fake_extract_builds_and_loads'),
    ('L3 loader: test rows joined to cut_input on label_id... via uid built from id only',
     "cut_pairs = join_one_to_one(truth, cut, 'label_uid')",
     "cut_pairs = join_one_to_one(truth, cut, 'label_id')", 'another_pano_in_cut_input'),
    ('G8a cell: bce point is the replicate mean',
     'values[arm] = (float(np.mean(point_aps)), rep_aps.mean(axis=0), float(row_bce.mean()), bce_reps)',
     'values[arm] = (float(np.mean(point_aps)), rep_aps.mean(axis=0), float(np.nanmean(bce_reps)), bce_reps)', 'unweighted_one'),
    ('S27 included tags rule on every row',
     'positives = np.asarray(Y)[np.asarray(mask)].sum(axis=0)',
     'positives = np.asarray(Y).sum(axis=0)', 'scores_only_its_included_tags'),
    ('V1 a NaN bound reads as a reading',
     'if lo is None or hi is None or not (math.isfinite(lo) and math.isfinite(hi)):',
     'if lo is None or hi is None:', 'interval_reading'),
]
SYNTHETIC = ('TestTaggerLogic or TestTheTaggerRefusals or TestTheTaggerStudyOnSyntheticInputs or '
             'TestTheTaggerRefusalsReview2 or TestTheTaggerWiringOnSyntheticInputs or '
             'test_the_builder_keeps_labels_whose_ids_recur_across_cities')
if len(sys.argv) > 2 and sys.argv[2] == 'tagger':
    MUTANTS = [(name, old, new, '(%s) and (%s)' % (SYNTHETIC, k)) for name, old, new, k in TAGGER_MUTANTS]

# pytest's exit codes: 0 all passed, 1 some test failed, 2 interrupted, 3 internal error, 4 usage error, 5 no test
# collected. Only 1, with failures and no errors, is a kill.
KILLED_CODE, NO_TESTS_CODE = 1, 5


def run(text, k, collect_only=False):
    """(return code, the summary line, the last stderr line) of the selected tests against `text` as the study
    script; with collect_only, of collecting them."""
    d = os.path.join(WORK, 'm')
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, 'crop_sizing_consolidation.py'), 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([d, os.path.join(WT, 'reports', 'scripts'), WT]),
               PYTHONDONTWRITEBYTECODE='1')
    cmd = [sys.executable, '-m', 'pytest', TEST, '-q', '-p', 'no:cacheprovider', '-k', k]
    proc = subprocess.run(cmd + (['--collect-only'] if collect_only else []), cwd=WT, env=env, capture_output=True,
                          text=True)
    tail = [l for l in proc.stdout.splitlines() if 'passed' in l or 'failed' in l or 'error' in l
            or 'selected' in l or 'collected' in l][-1:]
    err = [l for l in proc.stderr.splitlines() if l.strip()][-1:]
    return proc.returncode, tail[0] if tail else proc.stdout[-200:], err[0] if err else ''


def main():
    # Review 1 of PR-B, nit 5: the copy lives outside the repo, so a selected test that needs the repo through the
    # script's own REPO_ROOT (the regeneration fixture) errors for every copy, mutated or not, and an error used to
    # count as a kill. Review 2 (agy findings 2 and 3): a selector that matches no test used to print SURVIVED. So,
    # before any mutant: every selector must collect at least one test, and the unmutated copy must pass them all.
    with open(SRC, encoding='utf-8') as f:
        text = f.read()
    for k in sorted({k for _, _, _, k in MUTANTS}):
        code, tail, err = run(text, k, collect_only=True)
        if code != 0:
            return 'selector %r collects no test (pytest exit %d: %s %s)' % (k, code, tail, err)
    code, tail, err = run(text, ' or '.join('(%s)' % k for _, _, _, k in MUTANTS))
    print('unmutated copy, every selection: %s' % tail, flush=True)
    if code != 0:
        return 'the unmutated copy does not pass its selections (pytest exit %d: %s); no mutant can be read' % (
            code, err)
    results = []
    for name, old, new, k in MUTANTS:
        if text.count(old) != 1:
            return '%s: its text occurs %d times in the script, not once' % (name, text.count(old))
        code, tail, err = run(text.replace(old, new), k)
        if code == NO_TESTS_CODE:
            return '%s: its selector collected no test' % name
        killed = code == KILLED_CODE and 'failed' in tail and 'error' not in tail
        verdict = 'KILLED' if killed else ('SURVIVED' if code == 0 else 'ERROR (pytest exit %d: %s)' % (code, err))
        results.append((name, k, killed, tail))
        print('%-48s %-36s %s  %s' % (name, k.replace('(%s) and ' % SYNTHETIC, ''), verdict, tail), flush=True)
    print('killed %d of %d' % (sum(r[2] for r in results), len(results)))
    return None


try:
    problem = main()
finally:
    shutil.rmtree(WORK, ignore_errors=True)  # review 2, agy finding 4: on every exit, the early ones included
if problem:
    sys.exit(problem)
