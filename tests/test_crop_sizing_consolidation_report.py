"""Tests for reports/scripts/crop_sizing_consolidation.py - the #186 consolidation of the crop-sizing evidence.

Split the way the v2 and v3 study tests are:

* the study's own logic, on synthetic ramps whose answers are known by construction (a pin against the
  committed artifact proves nothing about the code that produced it);
* the committed gold extract, and the reproduction of the v2, v3 and RampNet figures from it;
* the committed artifact regenerated from the committed inputs, which CI can do because the gold is
  committed here (`reports/data/2026-11-22-crop-sizing-consolidation/`);
* every number in the report's prose, transcribed from that artifact.

The criteria this study answers were committed before any of it ran:
`reports/plans/2026-11-22-issue-186-crop-sizing-consolidation-plan.md`.
"""

import copy
import csv
import gzip
import hashlib
import io
import json
import math
import os
import random
import re
import sys

import numpy as np
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO_ROOT, 'reports', 'scripts')
for p in (REPO_ROOT, SCRIPTS):
    if p not in sys.path:
        sys.path.insert(0, p)

import CropRunner  # noqa: E402
import pano_pose  # noqa: E402
import crop_sizing_consolidation as cs  # noqa: E402
import crop_sizing_v3 as csv3  # noqa: E402

DATA_DIR = os.path.join(REPO_ROOT, 'reports', 'data', '2026-11-22-crop-sizing-consolidation')
SUMMARY_JSON = os.path.join(REPO_ROOT, 'reports', 'data', '2026-11-22-crop-sizing-consolidation.json')
REPORT_MD = os.path.join(REPO_ROOT, 'reports', '2026-11-22-crop-sizing-consolidation.md')
V2_JSON = os.path.join(REPO_ROOT, 'reports', 'data', '2026-08-19-crop-sizing-v2.json')
V3_JSON = os.path.join(REPO_ROOT, 'reports', 'data', '2026-09-26-crop-sizing-v3.json')
CITIES = ('richmond', 'sao_paulo', 'paterson', 'annapolis')


# A local absolute path: a drive letter (not inside a word, so https:// is not one) followed by one or two
# slashes or backslashes and a letter, or a POSIX home, or the user name. Built without writing a path out.
_LOCAL_PATH = re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:(?:' + re.escape(chr(92)) + r'{1,2}|/)[A-Za-z]'
                         r'|/Users/|/home/|jonf')


def _json_strings(obj):
    """Every string (key or value) in a decoded JSON document."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _json_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _json_strings(v)
    elif isinstance(obj, str):
        yield obj


def ramp(depression=10.0, bearing=0.0, pano_h=4096, box_w=200.0, box_h=60.0, pitch=0.0, roll=0.0,
         city='c', pano_id='p', key='det:0'):
    """A gold ramp at a known depression and bearing, its apron centred on the point."""
    pano_w = pano_h * 2
    x = (bearing + 180.0) / 360.0 * pano_w
    y = pano_h / 2 + CropRunner.elevation_deg_to_px(depression, pano_h)
    return {'city': city, 'pano_id': pano_id, 'key': key, 'kind': key.split(':')[0], 'provider': 'gsv',
            'pano_w': pano_w, 'pano_h': pano_h, 'x': x, 'y': y, 'box_w': box_w, 'box_h': box_h,
            'box_cx': x, 'box_cy': y, 'depression_deg': depression, 'pitch': pitch, 'roll': roll}


class TestStudyLogic:

    # -- the tilt model --------------------------------------------------------------------------

    @pytest.mark.parametrize('bearing,pitch,roll,sign', [(0.0, 2.0, 0.0, +1), (90.0, 0.0, 2.0, +1),
                                                          (180.0, 2.0, 0.0, -1), (-90.0, 0.0, 2.0, -1)])
    def test_the_modelled_stored_point_is_T_b_below_the_rig_pixel(self, bearing, pitch, roll, sign):
        """Derived from T(b) = pitch cos b + roll sin b alone (tilt.md), not from pano_pose: a gravity-
        horizontal direction sits T(b) ABOVE its rig row, so the gravity-frame pixel g is beta*T(b) of
        elevation BELOW the rig pixel r. b = 0, pitch +2, beta 0.95 gives g.y - r.y = +0.95*2*h/180. A
        swapped axis (pitch read at b = 90) or a flipped sign fails at least one row."""
        r = ramp(depression=10.0, bearing=bearing, pitch=pitch, roll=roll)
        gx, gy = cs.modelled_stored_point(r, beta=0.95)
        expected = sign * 0.95 * 2.0 * r['pano_h'] / 180.0
        assert gy - r['y'] == pytest.approx(expected, rel=0.02)

    def test_the_negated_pose_moves_the_point_the_other_way(self):
        r = ramp(depression=8.0, bearing=0.0, pitch=2.0)
        _, gy = cs.modelled_stored_point(r, beta=0.95)
        _, gneg = cs.modelled_stored_point(r, beta=0.95, sign=-1.0)
        assert gy - r['y'] == pytest.approx(r['y'] - gneg, rel=0.01)
        assert gy > r['y'] > gneg

    def test_the_multiplier_scales_the_pose(self):
        r = ramp(depression=8.0, bearing=0.0, pitch=1.0)
        _, g1 = cs.modelled_stored_point(r, beta=0.95)
        _, g3 = cs.modelled_stored_point(r, beta=0.95, multiplier=3.0)
        assert g3 - r['y'] == pytest.approx(3 * (g1 - r['y']), rel=0.01)

    def test_the_correction_returns_the_modelled_point_to_the_rig_pixel(self):
        """The round trip through production's own correction: corrected_pixel(g) = r. An identity of
        the inverse pair, so it is here beside the T(b) case above, not instead of it. Production's pose
        readers hand corrected_pixel a wrapped roll (pose_from_depth_artifact), so this does too."""
        rng = random.Random(3)
        for _ in range(25):
            r = ramp(depression=rng.uniform(-5, 40), bearing=rng.uniform(-180, 180),
                     pitch=rng.uniform(-4, 4), roll=rng.choice([rng.uniform(-4, 4), 359.2, 0.7]))
            gx, gy = cs.modelled_stored_point(r, beta=0.95)
            cx, cy = pano_pose.corrected_pixel(gx, gy, r['pano_w'], r['pano_h'], r['pitch'],
                                               pano_pose.wrap_deg(r['roll']), 0.95)
            assert (cx - r['x']) % r['pano_w'] == pytest.approx(0.0, abs=1e-6) or \
                (cx - r['x']) % r['pano_w'] == pytest.approx(r['pano_w'], abs=1e-6)
            assert cy == pytest.approx(r['y'], abs=1e-6)

    def test_roll_is_wrapped_before_beta_scales_it(self):
        """A raw record roll of 359.96 is -0.04 deg. Rotating by 359.96 is the same rotation, but
        0.95 * 359.96 is not 0.95 * -0.04, so an unwrapped roll moves g by about 18 degrees."""
        raw = ramp(depression=10.0, bearing=90.0, roll=359.96)
        wrapped = ramp(depression=10.0, bearing=90.0, roll=-0.04)
        assert cs.modelled_stored_point(raw, beta=0.95) == pytest.approx(
            cs.modelled_stored_point(wrapped, beta=0.95), abs=1e-6)

    def test_sizing_at_g_changes_the_window_on_a_posed_ramp(self):
        """Kills "size every configuration at r.y": with T != 0 and the window unclamped, S-grav's
        window differs from S-rig's, under both rules."""
        r = ramp(depression=12.0, bearing=0.0, pitch=3.0)
        for spec in (('v2', 2.5), ('v3', 5.8)):
            rig = cs.tilt_boxes([r], spec, 'S-rig')[0]
            grav = cs.tilt_boxes([r], spec, 'S-grav')[0]
            assert grav.width != rig.width, spec
            # Below the camera, a lower point is nearer, so its window is wider.
            assert grav.width > rig.width, spec

    def test_s_rig_is_the_rule_as_the_v3_study_cut_it(self):
        r = ramp(depression=12.0, bearing=30.0, pitch=3.0, roll=-1.0)
        assert cs.tilt_boxes([r], ('v2', 2.5), 'S-rig')[0] == csv3.window_for(r, rule='v2')
        assert cs.tilt_boxes([r], ('v3', 5.8), 'S-rig')[0] == csv3.window_for(r, width_m=5.8)

    def test_off_and_s_grav_have_identical_size_metrics(self):
        """Only the centre differs between the two (the flag never re-sizes), so every size metric
        agrees; containment is the only thing that may not."""
        rng = random.Random(5)
        ramps = [ramp(depression=rng.uniform(1, 30), bearing=rng.uniform(-180, 180), pitch=rng.uniform(-3, 3),
                      roll=rng.uniform(-3, 3), box_w=rng.uniform(80, 500), pano_id='p%d' % i)
                 for i in range(30)]
        for spec in (('v2', 2.5), ('v3', 5.8)):
            off = cs.point_metrics(ramps, cs.tilt_boxes(ramps, spec, 'Off'))
            grav = cs.point_metrics(ramps, cs.tilt_boxes(ramps, spec, 'S-grav'))
            for key in ('fill_p50', 'fill_log_sd', 'fill_p90_over_p10', 'r2', 'window_deg_p50',
                        'frac_clearing_too_tight', 'vfill_p50'):
                assert off[key] == grav[key], (spec, key)

    def test_off_centres_on_the_modelled_point(self):
        r = ramp(depression=12.0, bearing=0.0, pitch=3.0)
        gx, gy = cs.modelled_stored_point(r, beta=0.95)
        off = cs.tilt_boxes([r], ('v2', 2.5), 'Off')[0]
        grav = cs.tilt_boxes([r], ('v2', 2.5), 'S-grav')[0]
        assert off.top == int(round(gy - off.height / 2))
        assert grav.top == int(round(r['y'] - grav.height / 2))

    def test_the_click_noise_row_is_seeded_and_sized_in_elevation(self):
        rng = random.Random(9)
        ramps = [ramp(depression=rng.uniform(2, 20), pitch=1.0, pano_id='p%d' % i) for i in range(40)]
        a = cs.tilt_boxes(ramps, ('v3', 5.8), 'S-grav-noise', noise_seed=7)
        b = cs.tilt_boxes(ramps, ('v3', 5.8), 'S-grav-noise', noise_seed=7)
        clean = cs.tilt_boxes(ramps, ('v3', 5.8), 'S-grav')
        assert a == b
        assert a != clean
        sizes = cs.config_size_ys(ramps, 'S-grav-noise', noise_seed=7)
        clean_y = cs.config_size_ys(ramps, 'S-grav')
        noise_deg = [CropRunner.elevation_px_to_deg(s - c, r['pano_h']) for s, c, r in zip(sizes, clean_y, ramps)]
        assert np.std(noise_deg) == pytest.approx(cs.CLICK_NOISE_DEG, rel=0.35)

    def test_a_ramp_without_a_pose_has_no_tilt_configuration(self):
        r = dict(ramp(), pitch=None, roll=None, provider='mapillary')
        with pytest.raises(ValueError):
            cs.tilt_boxes([r], ('v2', 2.5), 'S-grav')

    # -- the rules -------------------------------------------------------------------------------

    def test_v2_at_its_shipped_scale_is_croprunners_v2(self):
        for dep in (0.0, 3.0, 9.0, 18.0, 30.0, 60.0):
            for h in (2048, 6656, 8192):
                y = h / 2 + CropRunner.elevation_deg_to_px(dep, h)
                assert cs.rule_fov_deg(('v2', CropRunner.CROP_SIZE_SCALE), y, h) == \
                    CropRunner.crop_window_fov_deg(y, h, sizing_rule='v2')

    def test_v2_scale_multiplies_the_angle_below_the_clamps(self):
        h = 6656
        y = h / 2 + CropRunner.elevation_deg_to_px(9.0, h)
        assert cs.rule_fov_deg(('v2', 3.0), y, h) == pytest.approx(cs.rule_fov_deg(('v2', 1.5), y, h) * 2)

    def test_v3_and_option_a_are_the_v3_studys(self):
        h = 8192
        for dep in (1.0, 8.0, 15.0, 33.0):
            y = h / 2 + CropRunner.elevation_deg_to_px(dep, h)
            at = CropRunner.label_depression_deg(y, h)   # the depression the v3 study reads off y
            assert cs.rule_fov_deg(('v3', 6.0), y, h) == csv3.v3_fov_at(at, 6.0)
            assert cs.rule_fov_deg(('A', 2.2), y, h) == csv3.rule_a_fov_at(at, 2.2)

    def test_a_fill_computed_by_hand(self):
        """One fill, from the formulas in CropRunner's docstrings rather than its functions: v2 at
        depression 10 deg on a 4096-high pano."""
        r = ramp(depression=10.0, pano_h=4096, box_w=300.0)
        h = 4096
        ref_offset = -10.0 / 180.0 * 6656.0
        distance = 19.80546390 + 0.01523952 * ref_offset
        size_ref = 8725.6 * distance ** -1.192
        deg = size_ref * (h / 6656.0) * 2.5 / h * 180.0
        width = int(round(deg / 360.0 * (2 * h)))
        box = cs.tilt_boxes([r], ('v2', 2.5), 'S-rig')[0]
        assert box.width == width
        assert cs.point_metrics([r], [box])['fill_p50'] == pytest.approx(300.0 / width, rel=1e-12)

    def test_the_square_rules_are_rampnets(self):
        """RampNet crop_window_eval.py's side functions, restated: v1-norm is the 2013 regression in its
        reference space scaled back, geo-v1.5 the flat-ground width over the 0.125 target ratio."""
        w, h = 8192, 4096
        y = h / 2 + CropRunner.elevation_deg_to_px(12.0, h)
        assert cs.square_side(('v1-norm', 1.0), y, w, h) == pytest.approx(CropRunner.predict_crop_size(y, h))
        assert cs.square_side(('v1-norm', 3.5), y, w, h) == pytest.approx(3.5 * CropRunner.predict_crop_size(y, h))
        d = 2.5 / math.tan(math.radians(12.0))
        assert cs.square_side(('geo', 2.5), y, w, h) == pytest.approx((1.5 / d) * (w / (2 * math.pi)) / 0.125)
        near = h / 2 + CropRunner.elevation_deg_to_px(80.0, h)
        assert cs.square_side(('geo', 2.5), near, w, h) == pytest.approx((1.5 / 2.0) * (w / (2 * math.pi)) / 0.125)
        assert cs.square_side(('geo', 1.7), y, w, h) > cs.square_side(('geo', 2.5), y, w, h)

    def test_the_square_window_is_rampnets_crop_window(self):
        left, top, size, shifted = cs.square_window(10.0, 50.0, 300.4, 1000, 500)
        assert (left, top, size, shifted) == ((10 - 150) % 1000, 0, 300, True)

    # -- metrics and the bootstrap ---------------------------------------------------------------

    def test_weighted_metrics_at_unit_weights_are_the_point_metrics(self):
        """The bootstrap's vectorised metrics and the point estimates are two code paths; at unit weights
        they must agree, so neither can drift from the other."""
        rng = random.Random(11)
        ramps = [ramp(depression=rng.uniform(0.5, 35), box_w=rng.uniform(50, 900), box_h=rng.uniform(20, 300),
                      bearing=rng.uniform(-180, 180), pano_id='p%d' % i) for i in range(41)]
        for spec in (('v2', 2.5), ('v3', 5.8), ('A', 2.2)):
            boxes = cs.tilt_boxes(ramps, spec, 'S-rig')
            point = cs.point_metrics(ramps, boxes)
            arrays = cs.ramp_arrays(ramps, boxes)
            vec = cs.weighted_metrics(arrays, np.ones((1, len(ramps))))
            for key in cs.BOOT_METRICS:
                assert vec[key][0] == pytest.approx(point[key], rel=1e-12, abs=1e-15), (spec, key)

    def test_the_weighted_percentile_is_nearest_rank_on_the_expanded_list(self):
        rng = np.random.default_rng(0)
        x = rng.normal(size=17)
        W = rng.integers(0, 4, size=(50, 17))
        W[W.sum(1) == 0, 0] = 1
        for q in (10, 50, 90, 2.5, 97.5):
            got = cs.weighted_percentile(x, W, q)
            for b in range(len(W)):
                expanded = np.repeat(x, W[b])
                assert got[b] == cs.pct(list(expanded), q)

    def test_the_bootstrap_resamples_panos_within_city(self):
        """Synthetic panos with UNEQUAL ramp counts, so resampling ramps instead of panos is caught: every
        ramp of a pano carries its pano's draw count, each city draws as many panos as it has, and the
        replicate size varies."""
        ramps = []
        for city, counts in (('a', (5, 1, 2)), ('b', (3, 1))):
            for i, c in enumerate(counts):
                ramps += [dict(ramp(city=city, pano_id='%s%d' % (city, i)), key='det:%d' % k) for k in range(c)]
        W = cs.pano_bootstrap_weights(ramps, 400, seed=1)
        assert W.shape == (400, len(ramps))
        panos = {}
        for j, r in enumerate(ramps):
            panos.setdefault((r['city'], r['pano_id']), []).append(j)
        for cols in panos.values():
            assert (W[:, cols] == W[:, cols[:1]]).all()
        first = {key: cols[0] for key, cols in panos.items()}
        for city, n_panos in (('a', 3), ('b', 2)):
            draws = sum(W[:, first[k]] for k in first if k[0] == city)
            assert (draws == n_panos).all()
        assert len(set(W.sum(1).tolist())) > 1
        assert (W == cs.pano_bootstrap_weights(ramps, 400, seed=1)).all()

    def test_the_weighted_isotonic_ceiling_is_the_v3_studys_at_unit_weights_and_counts_copies(self):
        """The ceiling's replicates use weighted_isotonic_r2; at unit weights it must be crop_sizing_v3's
        depression_only_ceiling, and a weight of 2 must equal the ramp listed twice."""
        rng = random.Random(8)
        ramps = [ramp(depression=rng.choice([2.0, 5.0, 5.0, 9.0, 14.0, 20.0, 31.0]) + rng.uniform(0, 1),
                      box_w=rng.uniform(60, 900), pano_id='p%d' % i) for i in range(40)]
        deps = np.array([csv3.depression(r) for r in ramps])
        logs = np.log([csv3.apron_deg(r) for r in ramps])
        assert cs.weighted_isotonic_r2(deps, logs, np.ones(40)) == pytest.approx(
            csv3.depression_only_ceiling(ramps)['isotonic_r2'], rel=1e-12)
        w = np.ones(40)
        w[3] = 2
        doubled = ramps + [ramps[3]]
        assert cs.weighted_isotonic_r2(deps, logs, w) == pytest.approx(
            csv3.depression_only_ceiling(doubled)['isotonic_r2'], rel=1e-12)

    def test_the_interval_is_the_nearest_rank_2_5_and_97_5_percentiles(self):
        values = list(range(201))
        assert cs.nearest_rank_interval(values) == (5, 195)
        assert cs.nearest_rank_interval([3.0, float('nan'), 1.0, 2.0]) == (1.0, 3.0)

    # -- the verdicts ----------------------------------------------------------------------------

    def test_criterion_2_needs_the_interval_and_three_cities(self):
        better = 'lower'
        assert cs.paired_verdict(-0.02, (-0.03, -0.01), [-0.01, -0.02, -0.03, 0.01], better, 3) == 'first'
        assert cs.paired_verdict(-0.02, (-0.03, -0.01), [-0.01, -0.02, 0.01, 0.01], better, 3) == 'none'
        assert cs.paired_verdict(-0.02, (-0.03, 0.001), [-0.01, -0.02, -0.03, -0.01], better, 3) == 'none'
        assert cs.paired_verdict(0.02, (0.01, 0.03), [0.01, 0.02, 0.03, 0.0], better, 3) == 'second'
        # A city at exactly 0 does not agree.
        assert cs.paired_verdict(0.02, (0.01, 0.03), [0.01, 0.02, 0.0, 0.0], better, 3) == 'none'
        # Higher is better (R²): the same numbers read the other way.
        assert cs.paired_verdict(0.02, (0.01, 0.03), [0.01, 0.02, 0.03, -0.01], 'higher', 3) == 'first'

    def test_the_tilt_verdict_combines_the_two_metrics(self):
        assert cs.tilt_rule_verdict({'fill_log_sd': 'first', 'r2': 'none'}) == 'g.y better'
        assert cs.tilt_rule_verdict({'fill_log_sd': 'none', 'r2': 'second'}) == 'r.y better'
        assert cs.tilt_rule_verdict({'fill_log_sd': 'first', 'r2': 'second'}) == 'not distinguishable'
        assert cs.tilt_rule_verdict({'fill_log_sd': 'none', 'r2': 'none'}) == 'not distinguishable'

    # -- selection ---------------------------------------------------------------------------------

    def test_the_selected_constant_is_the_nearest_grid_value_and_the_first_on_a_tie(self):
        ramps = [ramp(depression=d, box_w=150 + 8 * d, pano_id='p%d' % i) for i, d in enumerate((2, 6, 11, 17, 24))]
        grid = [4.0, 5.0, 6.0, 7.0]
        fills = [cs.point_metrics(ramps, [cs.cut_box(r, ('v3', w)) for r in ramps])['fill_p50'] for w in grid]
        assert cs.select_constant(ramps, 'v3', grid, fills[2]) == 6.0
        assert cs.select_constant(ramps, 'v3', grid, fills[2] + 1e-9) == 6.0
        capped = [ramp(depression=60.0)]
        assert cs.select_constant(capped, 'v3', grid, 0.0) == 4.0

    def test_leave_one_city_out_chooses_on_the_other_cities_only(self):
        """The held-out city is given aprons ten times wider: if it leaked into the choice the constant
        would move."""
        ramps = []
        for city, scale in (('a', 1.0), ('b', 1.0), ('c', 1.0), ('h', 10.0)):
            for i, d in enumerate((2.0, 5.0, 9.0, 14.0, 21.0)):
                ramps.append(ramp(depression=d, box_w=scale * (120 + 9 * d), city=city, pano_id='%s%d' % (city, i)))
        others = [r for r in ramps if r['city'] != 'h']
        grid = cs.WIDE_WIDTH_GRID
        assert cs.loco_constant(ramps, 'h', 'v3', grid, 'band') == cs.select_constant(others, 'v3', grid, cs.BAND_CENTRE_FILL)
        target = cs.point_metrics(others, [cs.cut_box(r, ('v2', 2.5)) for r in others])['fill_p50']
        assert cs.loco_constant(ramps, 'h', 'v3', grid, 'match_v2') == cs.select_constant(others, 'v3', grid, target)

    # -- power -------------------------------------------------------------------------------------

    def test_the_power_step_runs_without_apron_extents(self):
        """The power simulation must never read the gold's apron: it gets ramps with every box field
        removed, and still runs."""
        rng = random.Random(2)
        ramps = []
        for city in ('sao_paulo', 'paterson'):
            for i in range(6):
                r = ramp(depression=rng.uniform(2, 25), bearing=rng.uniform(-180, 180), pitch=rng.uniform(-3, 3),
                         roll=rng.uniform(-3, 3), city=city, pano_id='%s%d' % (city, i % 3))
                for field in ('box_w', 'box_h', 'box_cx', 'box_cy'):
                    del r[field]
                ramps.append(r)
        out = cs.power_simulation(ramps, ('v2', 2.5), {'sao_paulo': 0.3, 'paterson': 0.3}, multipliers=(1.0, 8.0),
                                  n_sims=4, n_boot=30, seed=0)
        assert [row['multiplier'] for row in out['rows']] == [1.0, 8.0]
        assert all(0.0 <= row['power'] <= 1.0 for row in out['rows'])

    def test_power_rises_with_the_tilt(self):
        """With no scatter at all the truth is exactly the window at g.y, so a large tilt is always seen;
        with a zero multiplier there is nothing to see."""
        rng = random.Random(4)
        ramps = []
        for city in ('sao_paulo', 'paterson'):
            for i in range(24):
                ramps.append(ramp(depression=rng.uniform(2, 22), bearing=rng.uniform(-180, 180),
                                  pitch=rng.uniform(-3, 3), roll=rng.uniform(-3, 3), city=city,
                                  pano_id='%s%d' % (city, i % 8)))
        out = cs.power_simulation(ramps, ('v3', 5.8), {'sao_paulo': 0.05, 'paterson': 0.05},
                                  multipliers=(0.0, 4.0), n_sims=6, n_boot=60, seed=1)
        power = {row['multiplier']: row['power'] for row in out['rows']}
        assert power[0.0] == 0.0
        assert power[4.0] == 1.0
        assert out['mde_multiplier'] == 4.0


def _gsv_ramps(n_per_city=24, panos_per_city=8, seed=4, max_tilt=3.0, depressions=(2, 22)):
    rng = random.Random(seed)
    out = []
    for city in ('sao_paulo', 'paterson'):
        for i in range(n_per_city):
            out.append(ramp(depression=rng.uniform(*depressions), bearing=rng.uniform(-180, 180),
                            pitch=rng.uniform(-max_tilt, max_tilt), roll=rng.uniform(-max_tilt, max_tilt), city=city,
                            pano_id='%s%d' % (city, i % panos_per_city), key='det:%d' % i,
                            box_w=rng.uniform(80, 600)))
    return out


def _fake_point(values):
    """point[rule]['strata'][stratum][metric] for paired_block, from {rule: {stratum: value}} (every metric the
    same value)."""
    return {rule: {'strata': {s: {m: v for m in list(cs.DISCRIMINATING) + list(cs.CHECKS)} for s, v in strata.items()}}
            for rule, strata in values.items()}


class TestTheRulesWhereTheyAreApplied:
    """PR #254 review 1, finding 6: each rule tested where the study applies it, not only on its own, so a
    mutant at the call site dies to a synthetic test rather than only to the committed artifact."""

    def test_power_mde_is_the_smallest_multiplier_reaching_the_target(self):
        out = cs.power_simulation(_gsv_ramps(), ('v3', 5.8), {'sao_paulo': 0.05, 'paterson': 0.05},
                                  multipliers=(0.0, 4.0, 8.0), n_sims=4, n_boot=60, seed=1)
        assert [r['power'] for r in out['rows']] == [0.0, 1.0, 1.0]
        assert out['mde_multiplier'] == 4.0

    def test_the_power_truth_can_be_either_coordinate(self):
        ramps = _gsv_ramps()
        sig = {'sao_paulo': 0.05, 'paterson': 0.05}
        g = cs.power_simulation(ramps, ('v3', 5.8), sig, multipliers=(4.0,), n_sims=4, n_boot=60, seed=1,
                                count_verdicts=True)
        r = cs.power_simulation(ramps, ('v3', 5.8), sig, multipliers=(4.0,), n_sims=4, n_boot=60, seed=1,
                                truth='r', count_verdicts=True)
        assert g['rows'][0]['verdicts'] == {'g.y better': 4, 'r.y better': 0, 'not distinguishable': 0}
        assert r['rows'][0]['verdicts'] == {'g.y better': 0, 'r.y better': 4, 'not distinguishable': 0}
        assert 'verdicts' not in cs.power_simulation(ramps, ('v3', 5.8), sig, multipliers=(4.0,), n_sims=1,
                                                     n_boot=20, seed=1)['rows'][0]

    def test_the_tilt_arm_and_the_power_step_need_both_gsv_cities(self, monkeypatch):
        seen = []
        real = cs.paired_verdict
        monkeypatch.setattr(cs, 'paired_verdict', lambda *a: (seen.append(a[4]), real(*a))[1])
        ramps = _gsv_ramps(n_per_city=6, panos_per_city=3)
        W = cs.pano_bootstrap_weights(ramps, 30, 2)
        cs.compare_configs(ramps, W, cs.tilt_boxes(ramps, ('v2', 2.5), 'S-grav'), cs.tilt_boxes(ramps, ('v2', 2.5), 'S-rig'))
        assert seen and set(seen) == {2}
        seen.clear()
        cs.power_simulation(ramps, ('v2', 2.5), {'sao_paulo': 0.3, 'paterson': 0.3}, multipliers=(1.0,), n_sims=2,
                            n_boot=20, seed=0)
        assert seen and set(seen) == {2}

    def test_paired_block_applies_three_of_four_cities_and_the_fold_rule(self):
        """v3 - v2: interval excludes 0, three cities agree: v3 better. option A - v2: the same interval, two
        cities agree: not distinguishable. A folds rule that took any fold would call A's mixed folds held."""
        c = cs.CITIES
        point = _fake_point({'v2_x2.5': dict(pooled=0.5, **{k: 0.5 for k in c}),
                             'v3_5.8m': dict(pooled=0.48, **dict(zip(c, (0.49, 0.49, 0.49, 0.51)))),
                             'A_x2.2': dict(pooled=0.48, **dict(zip(c, (0.49, 0.49, 0.51, 0.51))))})
        base = np.random.default_rng(0).normal(0.5, 0.001, 200)
        reps = {'v2_x2.5': {'pooled': {m: base for m in list(cs.DISCRIMINATING) + list(cs.CHECKS)}},
                'v3_5.8m': {'pooled': {m: base - 0.02 for m in list(cs.DISCRIMINATING) + list(cs.CHECKS)}},
                'A_x2.2': {'pooled': {m: base - 0.02 for m in list(cs.DISCRIMINATING) + list(cs.CHECKS)}}}
        folds = {'v3_minus_v2': {m: dict(zip(c, (-0.01, -0.01, -0.01, -0.03))) for m in cs.DISCRIMINATING},
                 'A_minus_v2': {m: dict(zip(c, (-0.01, -0.01, -0.01, 0.02))) for m in cs.DISCRIMINATING},
                 'v3_minus_A': {m: dict(zip(c, (0.0, 0.0, 0.0, 0.0))) for m in cs.DISCRIMINATING}}
        out = cs.paired_block(point, reps, folds)
        v3 = out['v3_minus_v2']['metrics']['fill_log_sd']
        assert v3['verdict'] == 'first' and v3['out_of_sample']['holds'] is True
        a = out['A_minus_v2']['metrics']['fill_log_sd']
        assert a['verdict'] == 'none' and a['out_of_sample']['holds'] is False
        assert v3['out_of_sample']['max_gap_to_in_sample'] == pytest.approx(0.04)  # Annapolis: -0.03 against +0.01
        assert out['v3_minus_A']['metrics']['fill_log_sd']['out_of_sample']['holds'] is False

    def test_the_small_rules_at_their_boundaries(self):
        assert cs.holds_out_of_sample(-0.1, {'a': -1, 'b': -2}) and not cs.holds_out_of_sample(-0.1, {'a': -1, 'b': 2})
        assert not cs.holds_out_of_sample(0.1, {'a': 1, 'b': 0}) and not cs.holds_out_of_sample(0.1, {'a': 1, 'b': None})
        assert cs.misses_floor((0.30, 0.449)) and not cs.misses_floor((0.30, 0.45))
        assert not cs.misses_floor((0.40, 0.55)), 'the floor is read on the upper end, not the lower'
        assert not cs.misses_floor((None, None))
        assert cs.in_band(0.28) and cs.in_band(0.44) and not cs.in_band(0.441) and not cs.in_band(0.279)
        both = {'mapillary_minus_gsv': {'differs': True}, 'annapolis_minus_richmond': {'differs': True}}
        assert cs.per_city_supported(both)
        for one in ('mapillary_minus_gsv', 'annapolis_minus_richmond'):
            assert not cs.per_city_supported(dict(both, **{one: {'differs': False}}))

    def test_leave_one_city_out_reads_its_rows_and_folds_through_those_rules(self):
        """The folds behind "holds out of sample" are read at the constants chosen under criterion (a), not (b).
        Ramps near the 90-degree cap make the two constants' windows differ beyond rounding."""
        rng = random.Random(6)
        ramps = []
        for k, city in enumerate(cs.CITIES):
            for i in range(10):
                d = rng.choice([rng.uniform(2, 15), rng.uniform(28, 50)])
                ramps.append(ramp(depression=d, box_w=(1 + 0.3 * k) * (120 + 12 * d) * rng.uniform(0.7, 1.4),
                                  city=city, pano_id='%s%d' % (city, i % 5), key='det:%d' % i))
        W = cs.pano_bootstrap_weights(ramps, 30, 5)
        out, folds = cs.loco_block(ramps, W)
        for held in cs.CITIES:
            rows = out[held]['rows']
            for row in rows.values():
                assert row['misses_floor'] == cs.misses_floor(row['clearing_interval'])
                assert row['in_band'] == cs.in_band(row['fill_p50'])
            for m in cs.DISCRIMINATING:
                assert folds['v3_minus_v2'][m][held] == pytest.approx(rows['v3_match_v2'][m] - rows['v2_x2.5_fixed'][m])
                assert folds['A_minus_v2'][m][held] == pytest.approx(rows['A_match_v2'][m] - rows['v2_x2.5_fixed'][m])
        assert any(out[h]['rows']['v3_band']['constant'] != out[h]['rows']['v3_match_v2']['constant'] for h in cs.CITIES)

    def test_s_neg_is_the_negated_pose(self):
        ramps = _gsv_ramps(n_per_city=5, panos_per_city=5)
        neg = cs.config_size_ys(ramps, 'S-neg')
        grav = cs.config_size_ys(ramps, 'S-grav')
        for r, n, g in zip(ramps, neg, grav):
            assert n == cs.modelled_stored_point(r, sign=-1.0)[1]
            if abs(g - r['y']) > 1e-6:
                assert (n - r['y']) * (g - r['y']) < 0

    def test_criterion_6_reads_g_y_better_when_the_aprons_follow_g_y(self):
        """Aprons drawn as the v2 window at g.y: tilt_block must read g.y better for v2 (S-grav minus S-rig, in
        that order), and S-neg must lose to S-rig."""
        rng = random.Random(12)
        ramps = _gsv_ramps(n_per_city=20, panos_per_city=10, seed=7, depressions=(4, 20))
        gy = cs.config_size_ys(ramps, 'S-grav')
        for r, y in zip(ramps, gy):
            r['box_w'] = cs.cut_box(r, ('v2', 2.5), size_y=y).width * 0.37 * math.exp(rng.gauss(0, 0.01))
        out = cs.tilt_block(ramps, cs.pano_bootstrap_weights(ramps, 200, 3))
        assert out['rules']['v2']['verdict'] == 'g.y better'
        assert out['rules']['v2']['grav_minus_rig']['r2']['pooled'] > 0
        # S-grav improves on S-rig here, so (nearly) every random shift is at least as harmful as it.
        assert out['rules']['v2']['random_shift_control']['share_at_least_as_harmful_as_grav']['r2'] > 0.95

    def test_the_replicate_target_is_each_replicates_own_v2_p50(self):
        """Replicates that are one city, the other, and both: each must select the width matched to ITS OWN v2
        fill p50, not the pooled one."""
        rng = random.Random(9)
        ramps = []
        for k, city in enumerate(('a', 'b')):
            for i in range(12):
                d = rng.uniform(3, 12) if k == 0 else rng.uniform(15, 25)
                ramps.append(ramp(depression=d, box_w=(1 + k) * (100 + 10 * d), city=city, pano_id='%s%d' % (city, i)))
        a = np.array([r['city'] == 'a' for r in ramps], float)
        W = np.stack([a, 1 - a, np.ones(len(ramps))])
        out = cs.selection_bootstrap_block(ramps, W)
        for grid_name, grid in (('v3_study_grid', csv3.GRID_M), ('wide_grid', cs.WIDE_WIDTH_GRID)):
            sel = sorted(cs.select_constant(sub, 'v3', grid, cs.v2_fill_p50(sub))
                         for sub in ([r for r in ramps if r['city'] == 'a'], [r for r in ramps if r['city'] == 'b'], ramps))
            block = out[grid_name]['match_v2']
            assert (block['p2_5'], block['p50'], block['p97_5']) == tuple(sel), grid_name

    def test_weighted_metrics_with_counts_are_the_point_metrics_of_the_expanded_list(self):
        """Integer weights, so a weight is a copy: every metric of a replicate equals the point metric of the
        list with each ramp repeated that many times (the unit-weight test cannot see a weight dropped)."""
        rng = random.Random(13)
        ramps = [ramp(depression=rng.uniform(0.5, 35), box_w=rng.uniform(50, 900), box_h=rng.uniform(20, 300),
                      bearing=rng.uniform(-180, 180), pano_id='p%d' % i) for i in range(25)]
        boxes = cs.tilt_boxes(ramps, ('v3', 5.8), 'S-rig')
        W = np.random.default_rng(1).integers(0, 4, size=(6, len(ramps)))
        W[:, 0] = 1
        vec = cs.weighted_metrics(cs.ramp_arrays(ramps, boxes), W)
        for b in range(len(W)):
            er = [r for r, k in zip(ramps, W[b]) for _ in range(k)]
            eb = [x for x, k in zip(boxes, W[b]) for _ in range(k)]
            point = cs.point_metrics(er, eb)
            for key in cs.BOOT_METRICS:
                assert vec[key][b] == pytest.approx(point[key], rel=1e-9, abs=1e-12), (b, key)

    def test_power_both_ways_draws_each_truth_at_the_modelled_tilt_and_labels_it(self, monkeypatch):
        """PR #254 review 2, B: on a strongly tilted synthetic gold with little scatter, the truth-at-g.y row must
        read g.y better and the truth-at-r.y row r.y better, at multiplier 1. Kept cheap: 4 simulations of 60
        replicates instead of 200 of 500."""
        calls = []
        real = cs.power_simulation

        def small(*a, **k):
            calls.append(k)
            return real(*a, **dict(k, n_sims=4, n_boot=60))
        monkeypatch.setattr(cs, 'power_simulation', small)
        monkeypatch.setattr(cs, 'POWER_SIMS', 4)
        monkeypatch.setattr(cs, 'committed_sigma', lambda name: {'sao_paulo': 0.02, 'paterson': 0.02})
        out = cs.power_both_ways_block(_gsv_ramps(max_tilt=8.0, depressions=(4, 20)))
        for rule in ('v2', 'v3'):
            assert out[rule]['truth_g_y'] == {'g.y better': 1.0, 'r.y better': 0.0, 'not distinguishable': 0.0}, rule
            assert out[rule]['truth_r_y'] == {'g.y better': 0.0, 'r.y better': 1.0, 'not distinguishable': 0.0}, rule
        assert {k['multipliers'] for k in calls} == {(1.0,)} and {k['truth'] for k in calls} == {'g', 'r'}

    def test_e14_on_the_gold_panos_measures_both_axes_and_wraps_roll(self, tmp_path):
        """PR #254 review 2, B: pitch exact and roll off by 1 deg everywhere (one roll served as 359.5) gives a mean
        absolute two-axis error of exactly 1 deg; an error on pitch only reads 0, an unwrapped roll reads ~36."""
        rows = []
        for i, (p, r) in enumerate([(-2.0, 0.5), (1.0, -1.5), (3.0, 359.5), (0.5, 2.0), (-1.0, 1.0)]):
            measured_roll = float(pano_pose.wrap_deg(r)) + 1.0
            rows.append({'pano_id': 'p%d' % i, 'status': 'ok', 'google_pitch_deg': p, 'pitch_deg': p,
                         'google_roll_deg': r, 'roll_deg': measured_roll})
        rows.append({'pano_id': 'q', 'status': 'declined', 'google_pitch_deg': None, 'pitch_deg': None,
                     'google_roll_deg': None, 'roll_deg': None})
        (tmp_path / cs.TILT_ROWS).write_text(json.dumps({'rows': rows}), encoding='utf-8')
        out = cs.e14_gold_block(str(tmp_path))
        assert out['mae_deg'] == pytest.approx(1.0, abs=1e-9)
        assert out['slope_pitch'] == pytest.approx(1.0) and out['slope_roll'] == pytest.approx(1.0)
        assert out['n_rows'] == 6 and out['n_fitted'] == 5 and out['status'] == {'declined': 1, 'ok': 5}

    def test_d6_reads_per_city_support_off_the_band_centre_block(self):
        """PR #254 review 2, B: aprons proportional to the v3 window, so the band-centre widths split the four
        cities and the v2-matched widths do not; per_city_supported must come from the band-centre block."""
        rng = random.Random(21)
        ramps = []
        for city, factor, provider in (('richmond', 1.4, 'mapillary'), ('annapolis', 2.2, 'mapillary'),
                                       ('sao_paulo', 1.0, 'gsv'), ('paterson', 1.0, 'gsv')):
            for i in range(10):
                r = dict(ramp(depression=rng.uniform(3, 18), city=city, pano_id='%s%d' % (city, i % 5),
                              key='det:%d' % i), provider=provider)
                r['box_w'] = factor * 0.36 * cs.cut_box(r, ('v3', 5.8)).width * math.exp(rng.gauss(0, 0.005))
                ramps.append(r)
        out = cs.d6_block(ramps, cs.pano_bootstrap_weights(ramps, 20, 4))
        assert cs.per_city_supported(out['band']) and not cs.per_city_supported(out['match_v2'])
        assert out['per_city_supported'] is True


def _sha(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


@pytest.fixture(scope='module')
def gold_rows():
    return cs.read_gold(os.path.join(DATA_DIR, cs.GOLD_CSV))


@pytest.fixture(scope='module')
def gold(gold_rows):
    return cs.boxed_ramps(gold_rows)


@pytest.fixture(scope='module')
def provenance():
    with open(os.path.join(DATA_DIR, cs.PROVENANCE_JSON), encoding='utf-8') as f:
        return json.load(f)


@pytest.fixture(scope='module')
def v2_ref():
    with open(V2_JSON, encoding='utf-8') as f:
        return json.load(f)


@pytest.fixture(scope='module')
def v3_ref():
    with open(V3_JSON, encoding='utf-8') as f:
        return json.load(f)


class TestTheGoldExtract:
    """The committed copy of RampNet's extent gold: what it holds, and that it is the file provenance names."""

    def test_the_counts(self, gold_rows, gold):
        assert len(gold_rows) == 705
        assert len(gold) == 658
        assert sum(1 for r in gold_rows if r['status'] == 'cant') == 47
        by_city = {c: sum(1 for r in gold if r['city'] == c) for c in CITIES}
        assert by_city == {'richmond': 299, 'sao_paulo': 119, 'paterson': 109, 'annapolis': 131}
        assert sum(1 for r in gold if r['kind'] == 'det') == 482
        assert sum(1 for r in gold if r['kind'] == 'missed') == 176

    def test_the_key_is_city_pano_key_and_unique(self, gold_rows):
        keys = [(r['city'], r['pano_id'], r['key']) for r in gold_rows]
        assert len(keys) == len(set(keys))
        assert 'label_id' not in gold_rows[0]

    def test_the_gsv_part_is_posed_and_the_mapillary_part_is_not(self, gold):
        gsv = [r for r in gold if r['provider'] == 'gsv']
        assert len(gsv) == 228 and len({r['pano_id'] for r in gsv}) == 70
        assert {r['city'] for r in gsv} == {'sao_paulo', 'paterson'}
        assert all(r['pitch'] is not None and r['roll'] is not None for r in gsv)
        assert all(r['pitch'] is None and r['roll'] is None for r in gold if r['provider'] == 'mapillary')
        assert max(r['roll'] for r in gsv) > 359, 'raw record rolls reach 359.96, which is why they are wrapped'

    def test_mapillary_ids_stay_strings(self, gold_rows):
        richmond = [r['pano_id'] for r in gold_rows if r['city'] == 'richmond']
        assert all(isinstance(p, str) and p.isdigit() for p in richmond)

    def test_no_attribution_field_is_copied(self, gold_rows):
        assert tuple(gold_rows[0]) == cs.GOLD_COLUMNS
        with open(os.path.join(DATA_DIR, cs.GOLD_CSV), encoding='utf-8') as f:
            assert '\u00a9' not in f.read()

    def test_the_hashes_match_provenance(self, provenance):
        assert provenance['extracts'], 'provenance lists no extract'
        for name, entry in provenance['extracts'].items():
            assert _sha(os.path.join(DATA_DIR, name)) == entry['sha256'], name
        assert len(provenance['rampnet_commit']) == 40
        assert provenance['labeler_commit'] == cs.LABELER_COMMIT
        assert provenance['gold_rows'] == 705

    def test_the_files_are_byte_stable_on_checkout(self):
        """Hashed files must not be normalised by git: .gitattributes marks the folder -text."""
        import subprocess
        out = subprocess.run(['git', '-C', REPO_ROOT, 'check-attr', 'text', '--',
                              'reports/data/2026-11-22-crop-sizing-consolidation/gold.csv'],
                             capture_output=True, text=True, check=True).stdout
        assert out.strip().endswith(': text: unset'), out

    def test_no_committed_file_of_this_study_names_a_machine(self):
        """No local absolute path in the extract, the script, the report or the criteria. Checked on the raw text
        AND on every decoded JSON string, because JSON doubles a backslash and a plain substring search for a
        Windows path then cannot match (review 1 of PR #254, finding 1). Any drive-letter path counts."""
        files = [os.path.join(root, name) for root, _, names in os.walk(DATA_DIR) for name in names]
        assert len(files) >= 9, 'the extract folder is missing or nearly empty'
        files += [os.path.join(SCRIPTS, 'crop_sizing_consolidation.py'), REPORT_MD,
                  os.path.join(REPO_ROOT, cs.CRITERIA_FILE)]
        for path in files:
            opener = gzip.open if path.endswith('.gz') else open
            with opener(path, 'rt', encoding='utf-8') as f:
                text = f.read()
            texts = [text]
            if path.endswith('.json'):
                texts += list(_json_strings(json.loads(text)))
            for t in texts:
                assert not _LOCAL_PATH.search(t), (path, _LOCAL_PATH.search(t).group(0))

    def test_the_path_check_sees_a_json_escaped_path(self):
        """Guards the guard: the path a JSON file stores with doubled backslashes is still found."""
        path = 'E:' + chr(92) + 'Work' + chr(92) + 'x'
        text = json.dumps({'from': path})
        assert chr(92) * 2 in text
        assert any(_LOCAL_PATH.search(t) for t in [text] + list(_json_strings(json.loads(text))))
        assert _LOCAL_PATH.search('see /home/someone/x') and not _LOCAL_PATH.search('<RampNet>' + chr(92) + 'benchmark')

    def test_the_plan_snapshot_is_the_labeler_file_with_one_path_redacted(self, provenance):
        assert [(r['pattern'], r['to']) for r in provenance['snapshot_redactions']] == list(cs.SNAPSHOT_REDACTIONS)
        assert all(len(r['removed_sha256']) == 64 for r in provenance['snapshot_redactions'])
        with open(os.path.join(DATA_DIR, cs.PLAN_SNAPSHOT), encoding='utf-8') as f:
            text = f.read()
        assert cs.SNAPSHOT_REDACTIONS[0][1] in text
        assert 'v1-norm' in text


class TestItReproducesTheEarlierReports:
    """The new scorer is the old scorer, on the committed gold, before any new column is trusted. Expected
    keys are listed explicitly, so a renamed key fails rather than silently dropping out of a comparison."""

    V2_KEYS = ('fill_p10', 'fill_p50', 'fill_p90', 'frac_clearing_too_tight', 'containment', 'fits_by_size',
               'stored_width_p50', 'stored_width_p90', 'window_deg_p10', 'window_deg_p50', 'window_deg_p90')
    V3_KEYS = V2_KEYS + ('fill_log_sd', 'fill_p90_over_p10')

    @staticmethod
    def _scored(ramps, spec):
        return cs.point_metrics(ramps, [cs.cut_box(r, spec) for r in ramps])

    @staticmethod
    def _blocks(gold):
        out = {c: [r for r in gold if r['city'] == c] for c in CITIES}
        out['pooled'] = gold
        return out

    def test_v2_equals_the_v2_artifact(self, gold, v2_ref):
        for name, ramps in self._blocks(gold).items():
            ref = v2_ref['pooled'] if name == 'pooled' else v2_ref['cities'][name]
            mine = self._scored(ramps, ('v2', 2.5))
            assert mine['n'] == ref['n']
            for key in self.V2_KEYS:
                assert mine[key] == pytest.approx(ref['v2'][key], rel=1e-12), (name, key)

    def test_v2_and_v3_equal_the_v3_artifact(self, gold, v3_ref):
        for name, ramps in self._blocks(gold).items():
            ref = v3_ref['pooled'] if name == 'pooled' else v3_ref['cities'][name]
            for rule, spec in (('v2', ('v2', 2.5)), ('v3', ('v3', 5.8))):
                mine = self._scored(ramps, spec)
                for key in self.V3_KEYS:
                    assert mine[key] == pytest.approx(ref[rule][key], rel=1e-12), (name, rule, key)
                assert mine['r2'] == pytest.approx(ref['r2'][rule], rel=1e-9), (name, rule)
            assert csv3.depression_only_ceiling(ramps)['isotonic_r2'] == pytest.approx(
                ref['r2']['ceiling']['isotonic_r2'], rel=1e-9)

    def test_option_a_equals_the_v3_artifact(self, gold, v3_ref):
        a = v3_ref['rule_a_blend_powerlaw']
        assert cs.select_constant(gold, 'A', csv3.RULE_A_SCALE_GRID, cs.v2_fill_p50(gold)) == a['matched_scale'] == 2.2
        mine = self._scored(gold, ('A', a['matched_scale']))
        for key in ('fill_p50', 'fill_log_sd', 'fill_p90_over_p10', 'frac_clearing_too_tight', 'containment'):
            assert mine[key] == pytest.approx(a['pooled_matched'][key], rel=1e-12), key
        assert mine['r2'] == pytest.approx(a['pooled_matched']['r2'], rel=1e-9)

    def test_the_selected_widths_are_the_v3_studys(self, gold, v3_ref):
        sel = v3_ref['selection']
        assert cs.select_constant(gold, 'v3', csv3.GRID_M, cs.v2_fill_p50(gold)) == sel['matched_context_width_m']
        assert cs.select_constant(gold, 'v3', csv3.GRID_M, cs.BAND_CENTRE_FILL) == sel['band_centre_width_m']

    @pytest.mark.parametrize('city', CITIES)
    def test_the_square_rules_equal_rampnets_committed_summaries(self, gold, city):
        """Read from the copied crop_window_eval_<city>.json, never typed in here: detection mode, v1-norm
        and geo-v1.5 at RampNet's own constants, and v1-norm's rescale sweep at x3.5."""
        with open(os.path.join(DATA_DIR, cs.EVAL_JSON % city), encoding='utf-8') as f:
            ref = json.load(f)
        assert ref['inputs']['cam_height_m'] == 2.5
        ramps = [r for r in gold if r['city'] == city]
        checked = 0
        for rule, spec in (('v1-norm', ('v1-norm', 1.0)), ('geo-v1.5', ('geo', 2.5))):
            mine = cs.rampnet_summary(ramps, spec)
            theirs = ref['summary']['detection'][rule]
            for key in cs.RAMPNET_SUMMARY_KEYS:
                assert mine[key] == pytest.approx(theirs[key], rel=1e-9), (rule, key)
                checked += 1
        row = next(r for r in ref['rescale_sweep']['v1-norm'] if r['k'] == 3.5)
        mine = cs.rampnet_sweep_row(ramps, ('v1-norm', 1.0), 3.5)
        for key in cs.RAMPNET_SWEEP_KEYS:
            assert mine[key] == pytest.approx(row[key], rel=1e-9), key
            checked += 1
        assert checked == 2 * len(cs.RAMPNET_SUMMARY_KEYS) + len(cs.RAMPNET_SWEEP_KEYS)


@pytest.mark.skipif(not (os.environ.get('RAMPNET_ROOT') and os.environ.get('AUTO_LABELER_ROOT')),
                    reason='set RAMPNET_ROOT and AUTO_LABELER_ROOT to checkouts to regenerate the extract')
def test_the_extracts_reproduce_from_rampnet(provenance):
    """`extract` against a RampNet checkout at provenance's commit (and an auto-labeler checkout holding the
    snapshot's commit) rebuilds every committed extract file byte for byte. Reads committed blobs only."""
    import subprocess
    root = os.environ['RAMPNET_ROOT']
    head = subprocess.run(['git', '-C', root, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    if head != provenance['rampnet_commit']:
        pytest.skip('RAMPNET_ROOT is at %s, not the committed %s' % (head[:7], provenance['rampnet_commit'][:7]))
    files = cs.build_extract(root, os.environ['AUTO_LABELER_ROOT'])
    assert set(files) == set(provenance['extracts']) | {cs.PROVENANCE_JSON}
    for name, data in files.items():
        with open(os.path.join(DATA_DIR, name), 'rb') as f:
            assert f.read() == data, name


# ---------------------------------------------------------------------------------------------------------
# The committed artifact, regenerated from the committed inputs. The full run measured 33 s on a Windows dev box
# at cdca833 and about 45 s after review 1's post-hoc checks (622cc3c)
# (2026-11-22), under the plan's 60 s line, so CI regenerates every block, intervals included.

@pytest.fixture(scope='module')
def summary():
    with open(SUMMARY_JSON, encoding='utf-8') as f:
        return json.load(f)


@pytest.fixture(scope='module')
def regenerated(gold, gold_rows):
    fresh, boxes_by_rule, gsv_ramps = cs.build_summary(gold, gold_rows)
    raw, n = cs.per_ramp_rows(gold, boxes_by_rule, gsv_ramps, cs.tilt_boxes_for_rows(gsv_ramps))
    return fresh, raw, n


# Every key whose value depends on the bootstrap replicates (or, for power, on the simulation).
INTERVAL_KEYS = {'rule_intervals', 'ceiling_intervals', 'interval', 'clearing_interval', 'fill_p50_interval',
                 'width_intervals', 'verdict', 'control_verdict', 'misses_floor', 'differs', 'per_city_supported',
                 'p2_5', 'p50', 'p97_5', 'share_5_8', 'share_6_0', 'undefined_replicates', 'power',
                 'reading'}


def _split(obj, keep_interval):
    """The point-estimate part of an artifact (keep_interval False) or its interval part (True)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in INTERVAL_KEYS:
                if keep_interval:
                    out[k] = v
            else:
                sub = _split(v, keep_interval)
                if not keep_interval or sub not in ({}, [], None):
                    out[k] = sub
        return out
    if isinstance(obj, list):
        return [_split(v, keep_interval) for v in obj] if not keep_interval else \
            [s for s in (_split(v, True) for v in obj) if s not in ({}, [], None)]
    return obj if not keep_interval else None


def _approx_equal(a, b, path=''):
    """Exact for strings, ints and bools; floats to 1e-9 relative, since CI's numpy is not this box's."""
    if isinstance(a, dict):
        assert isinstance(b, dict) and set(a) == set(b), (path, sorted(set(a) ^ set(b or {})))
        for k in a:
            _approx_equal(a[k], b[k], path + '.' + str(k))
    elif isinstance(a, list):
        assert isinstance(b, list) and len(a) == len(b), path
        for i, (x, y) in enumerate(zip(a, b)):
            _approx_equal(x, y, '%s[%d]' % (path, i))
    elif isinstance(a, float) or isinstance(b, float):
        assert b == pytest.approx(a, rel=1e-9, abs=1e-12), path
    else:
        assert a == b, path


class TestTheArtifactRegenerates:

    def test_the_point_estimates_reproduce_from_committed_inputs(self, summary, regenerated):
        fresh = regenerated[0]
        committed = {k: v for k, v in summary.items() if k != 'meta'}
        point = _split(committed, False)
        assert point['rules'] and point['tilt'] and point['loco'], 'the split dropped a block'
        _approx_equal(point, _split(fresh, False))

    def test_the_intervals_reproduce_from_committed_inputs(self, summary, regenerated):
        fresh = regenerated[0]
        committed = {k: v for k, v in summary.items() if k != 'meta'}
        intervals = _split(committed, True)
        assert intervals['rule_intervals'] and intervals['paired'] and intervals['power']
        _approx_equal(intervals, _split(fresh, True))

    def test_the_per_ramp_rows_reproduce(self, summary, regenerated):
        raw, n = regenerated[1], regenerated[2]
        assert summary['meta']['per_ramp_rows'] == n
        assert hashlib.sha256(raw).hexdigest() == summary['meta']['per_ramp_csv_sha256']
        with gzip.open(os.path.join(DATA_DIR, cs.PER_RAMP_CSV), 'rb') as f:
            assert f.read() == raw

    def test_the_power_block_is_the_one_committed_first(self, summary):
        with open(os.path.join(DATA_DIR, cs.POWER_FIRST_JSON), encoding='utf-8') as f:
            first = json.load(f)
        assert first['power'] == summary['power']
        assert first['criteria_commit'] == cs.CRITERIA_COMMIT == summary['meta']['criteria_commit']

    def test_the_inputs_are_the_committed_extract(self, summary, provenance):
        for name, sha in summary['meta']['inputs_sha256'].items():
            assert provenance['extracts'][name]['sha256'] == sha, name
        assert 'study --write reports/data/2026-11-22-crop-sizing-consolidation.json' in summary['meta']['generated_by']

    def test_the_split_is_not_vacuous(self):
        sample = {'a': 1.0, 'interval': [0, 1], 'b': {'verdict': 'x', 'c': 2}}
        assert _split(sample, False) == {'a': 1.0, 'b': {'c': 2}}
        assert _split(sample, True) == {'interval': [0, 1], 'b': {'verdict': 'x'}}


def assert_every_key_is_claimed_once(summary):
    pops = summary['populations']
    claimed = (pops['gold']['covers'] + pops['gold_gsv']['covers'] + pops['mapillary_no_pose']['covers']
               + pops['clamp_census']['covers'] + pops['tagger_all']['covers'] + pops['tagger_test']['covers']
               + pops['no_population'])
    assert len(claimed) == len(set(claimed)), claimed
    assert set(claimed) == set(summary) - {'meta', 'populations'}


class TestEveryFigureIsClaimedByOnePopulation:

    def test_the_committed_artifact(self, summary):
        assert_every_key_is_claimed_once(summary)
        pops = summary['populations']
        assert pops['gold']['n'] == 658 and pops['gold_gsv']['n'] == 228 and pops['mapillary_no_pose']['n'] == 430
        assert pops['gold']['n'] == pops['gold_gsv']['n'] + pops['mapillary_no_pose']['n']

    def test_a_new_key_must_be_claimed(self, summary):
        """The claim is computed from the summary, so a key added without a population fails."""
        extra = dict(summary, unclaimed_block={'x': 1})
        extra['populations'] = cs.populations(extra)
        with pytest.raises(AssertionError):
            assert_every_key_is_claimed_once(extra)


# ---------------------------------------------------------------------------------------------------------
# Every number in the report, transcribed from a committed file.

@pytest.fixture(scope='module')
def report():
    """The report with whitespace runs collapsed, so a wrapped phrase still matches."""
    with open(REPORT_MD, encoding='utf-8') as f:
        return ' '.join(f.read().split())


def _neg(text):
    return text.replace('-', '−')


def _eval_json(city):
    with open(os.path.join(DATA_DIR, cs.EVAL_JSON % city), encoding='utf-8') as f:
        return json.load(f)


def _smallest_scale(city, containment):
    return min(r['k'] for r in _eval_json(city)['rescale_sweep']['v1-norm'] if r['containment'] >= containment)


class TestReportMatchesTheArtifact:

    def test_every_table_is_the_scripts(self, summary, report):
        """The tables are printed by `tables` from the artifact; each line must appear in the report."""
        checked = 0
        for table in cs.REPORT_TABLES:
            for line in table(summary):
                assert ' '.join(line.split()) in report, line
                checked += 1
        assert checked > 100

    def test_the_gold(self, summary, report):
        g = summary['gold']
        assert '%d items, %d boxed' % (g['n_items'], g['n_boxed']) in report
        assert 'on the %d GSV ramps' % summary['tilt']['n_ramps'] in report
        assert 'The %d Mapillary ramps have no pose' % summary['no_pose']['n'] in report
        assert 'Its %d ramps on %d panos' % (g['by_city']['annapolis'], g['panos_by_city']['annapolis']) in report

    def test_the_reproduction(self, summary, report):
        rep = summary['reproduction']
        assert "option A's matched scale (×%.1f)" % rep['option_a_matched_scale'] in report
        assert "%.1f m matched to v2's pooled fill p50 of %.3f, %.1f m at the band centre" % (
            rep['v3_matched_width_m'], rep['v2_pooled_fill_p50'], rep['v3_band_centre_width_m']) in report
        n_values = len(CITIES) * (2 * len(cs.RAMPNET_SUMMARY_KEYS) + len(cs.RAMPNET_SWEEP_KEYS))
        assert 'in all four cities, %d values in all' % n_values in report

    def test_rampnets_rounds_from_the_copied_summaries(self, report):
        names = {'sao_paulo': 'São Paulo', 'paterson': 'Paterson', 'richmond': 'Richmond', 'annapolis': 'Annapolis'}
        order = ('sao_paulo', 'paterson', 'richmond', 'annapolis')
        parts = ['×%.1f in %s' % (_smallest_scale(c, 0.985), names[c]) for c in order]
        assert '%s, %s, %s and %s' % tuple(parts) in report
        det = _eval_json('richmond')['summary']['detection']
        assert 'geo-v1.5 containment %.3f and an apron aspect of %.2f:1' % (
            det['geo-v1.5']['containment'], det['v1-norm']['box_aspect_p50']) in report
        assert _smallest_scale('richmond', 0.995) == 3.5
        assert 'the square scale RampNet needed to contain 99.5% of Richmond' in report

    def test_e14_from_the_copied_validation_summary(self, report):
        with open(os.path.join(DATA_DIR, cs.TILT_SUMMARY), encoding='utf-8') as f:
            v = json.load(f)
        s = lambda block: (block['sign_test_accepted']['pitch']['slope'], block['sign_test_accepted']['roll']['slope'])  # noqa: E731
        p, r = s(v['all'])
        pp, pr = s(v['by_split_all']['paterson'])
        sp, sr = s(v['by_split_all']['sao_paulo'])
        assert ('slopes %s (pitch) and %s (roll), MAE %s°, on %d accepted panos; Paterson %s / %s and São Paulo '
                '%s / %s' % (p, r, v['all']['accepted']['mae_deg'], v['all']['accepted']['n'], pp, pr, sp, sr)) in report

    def test_the_tagger_maps_from_the_pilot(self, report):
        maps = {}
        with open(os.path.join(DATA_DIR, 'pilot', 'probe_ap_repro.out.txt'), encoding='utf-8') as f:
            for line in f:
                arm = line.split()[0]
                maps[arm] = line.split("'logit': ")[1].split(',')[0]
        assert 'control %s, fov25 %s, fov50 %s, fov90 %s' % (
            maps['control'], maps['fov25'], maps['fov50'], maps['fov90']) in report

    def test_the_judge_rounds_from_the_snapshot(self, report):
        with open(os.path.join(DATA_DIR, cs.PLAN_SNAPSHOT), encoding='utf-8') as f:
            snap = f.read()
        for token in ('132 comparisons', '112 comparisons', '144 crops', '**0.49**', '0.46–0.54', '68%', '74%'):
            assert token in snap, token
        assert ('132 and 112 forced choices, 144 absolute judgements, "too tight" above fill 0.49 (95% CI '
                '0.46-0.54), 68% clearing at ×2.5') in report
        assert '74% at 1:1, 3:2 and 2:1 alike' in report

    def test_the_pilot_disclosure_from_the_pilot_output(self, report):
        rows = {}
        with open(os.path.join(DATA_DIR, 'pilot', 'probe_tilt.out.txt'), encoding='utf-8') as f:
            for line in f:
                city = line.split()[0]
                dy = line.split('p50/p90/max [')[1].split(']')[0].split()
                shares = line.split('share moved >10% v2 ')[1].split(' v3 ')
                rows[city] = (dy[0], dy[1], round(100 * float(shares[0])), round(100 * float(shares[1])))
        sp, pa = rows['sao_paulo'], rows['paterson']
        assert ('|dy| p50 %s° / p90 %s° in São Paulo and %s° / %s° in Paterson' % (sp[0], sp[1], pa[0], pa[1])) in report
        assert ('%d%% (v2) and %d%% (v3) in São Paulo, %d%% and %d%% in Paterson' % (sp[2], sp[3], pa[2], pa[3])) in report
        assert "São Paulo's |dy| p90 reads %.3f° in the artifact against the pilot's %s°" % (
            summary_shift_p90(), sp[1]) in report

    def test_the_tilt_prose(self, summary, report):
        t = summary['tilt']
        assert ("R² %.3f of the GSV aprons' log width at r.y and %.3f at g.y"
                % (t['isotonic_ceiling']['at_r_y'], t['isotonic_ceiling']['at_g_y'])) in report
        v2, v3 = t['rules']['v2'], t['rules']['v3']
        assert 'Criterion 6 reads **%s** for v2 and **%s** for v3' % (v2['verdict'], v3['verdict']) in report
        assert v2['control_verdict'] == v3['control_verdict'] == 'not distinguishable'
        assert ('moves %.1f%% of v2 windows and %.1f%% of v3 windows' % (
            100 * v2['share_window_moves_over_10pct'], 100 * v3['share_window_moves_over_10pct'])) in report
        off2, off3 = v2['off_minus_grav_containment'], v3['off_minus_grav_containment']
        assert 'containment by %s [%s, %s] under v2 and by %.3f under v3' % (
            _neg('%+.4f' % off2['pooled']), _neg('%.4f' % off2['interval'][0]), '%.4f' % off2['interval'][1],
            off3['pooled']) in report
        sel = summary['selection_at_gy']
        assert 'gives %.1f m matched and %.1f m at the band centre' % (
            sel['matched_context_width_m'], sel['band_centre_width_m']) in report
        assert sel['matched_context_width_m'] == sel['at_r_y']['matched_context_width_m']

    def test_the_outcome_matches_the_verdicts(self, summary, report):
        p = summary['paired']
        assert all(p[name]['metrics'][m]['verdict'] == 'first' for name in ('v3_minus_v2', 'A_minus_v2')
                   for m in cs.DISCRIMINATING)
        assert all(p[name]['metrics'][m]['out_of_sample']['holds'] for name in ('v3_minus_v2', 'A_minus_v2')
                   for m in cs.DISCRIMINATING)
        d7 = p['v3_minus_A']['metrics']
        assert d7['r2']['verdict'] == 'first' and d7['fill_log_sd']['verdict'] == d7['fill_p90_over_p10']['verdict'] == 'none'
        assert not any(row['misses_floor'] for held in summary['loco'].values() for row in held['rows'].values())
        assert 'no held-out city misses the 45% floor' in report
        assert summary['d6']['band']['mapillary_minus_gsv']['differs'] and summary['d6']['per_city_supported']
        assert not summary['d6']['match_v2']['mapillary_minus_gsv']['differs']

    def test_shape_and_camera_and_s4(self, summary, report):
        sh = summary['shape']
        c = sh['apron_aspect_by_city_p50']
        assert '%.3f pooled (Richmond %.3f, São Paulo %.3f, Paterson %.3f, Annapolis %.3f)' % (
            sh['apron_aspect_w_over_h_p50'], c['richmond'], c['sao_paulo'], c['paterson'], c['annapolis']) in report
        r = summary['rules']
        assert 'vertical fill p50 is %.3f under v2 ×2.5 and %.3f under v1-norm ×3.5' % (
            r['v2_x2.5']['strata']['pooled']['vfill_p50'], r['v1norm_x3.5_square']['strata']['pooled']['vfill_p50']) in report
        assert 'every v3 window to %.1e°' % summary['camera_heights']['w_over_h_identity_max_abs_deg'] in report
        with open(os.path.join(REPO_ROOT, 'reports', 'data', '2026-09-26-tilt-s4-extent-gold.json'), encoding='utf-8') as f:
            s4 = json.load(f)
        assert 'S4 had %d pairs where its design needed %d' % (s4['n_pairs'], s4['min_pairs_to_analyse']) in report

    def test_the_decisions_quote_the_artifact(self, summary, report):
        r = summary['rules']
        assert 'option A clears more (%.1f%% against %.1f%% pooled)' % (
            100 * r['A_x2.2']['strata']['pooled']['frac_clearing_too_tight'],
            100 * r['v3_5.8m']['strata']['pooled']['frac_clearing_too_tight']) in report
        ann = summary['loco']['annapolis']['rows']['A_match_v2']
        assert 'Option A clears it best (%.1f%% held out)' % (100 * ann['clearing']) in report
        best = max(summary['loco']['annapolis']['rows'].values(), key=lambda row: row['clearing'])
        assert best is ann

    def test_the_criteria_commit_is_named(self, summary, report):
        assert 'commit `%s`' % cs.CRITERIA_COMMIT[:7] in report
        assert summary['meta']['criteria_file'] in report.replace('](plans/', '](reports/plans/') or \
            os.path.basename(summary['meta']['criteria_file']) in report

    def test_the_pre_stated_tilt_reading_is_applied_to_v3(self, summary, report):
        """PR #254 review 1, finding 2: v3's outcome is exactly the case criterion 6 pre-stated a reading for,
        so the report must say it, in the criteria file's words, in the outcome and in section 5.7."""
        v3 = summary['tilt']['rules']['v3']
        assert v3['verdict'] == v3['control_verdict'] == 'not distinguishable'
        with open(os.path.join(REPO_ROOT, cs.CRITERIA_FILE), encoding='utf-8') as f:
            criteria = ' '.join(f.read().split())
        assert 'the gold cannot tell, and the recommendation on #197\'s prerequisite is to keep sizing at the stored y' in criteria
        assert 'the report says the gold cannot see tilt at all' in criteria
        assert report.count('cannot see tilt at all') >= 3
        assert ('*the gold cannot tell, and the recommendation on #197\'s prerequisite is to keep sizing at the stored y '
                'on physical grounds; since g.y against g-.y is also not distinguishable, the gold cannot see tilt at '
                'all* (under v3)') in report
        assert '**After the result, and not pre-stated.**' in report

    def test_the_review_1_figures(self, summary, report):
        t = summary['tilt']['rules']
        for rule, label in (('v2', 'v2'), ('v3', 'v3')):
            rs = t[rule]['random_shift_control']
            assert rs['post_hoc'].startswith('added after the criteria')
        g2, g3 = t['v2']['random_shift_control'], t['v3']['random_shift_control']
        assert ('%.1f%% of those draws raise fill log-sd at least as much as S-grav and %.1f%% lower R² at least as much'
                % (100 * g2['share_at_least_as_harmful_as_grav']['fill_log_sd'],
                   100 * g2['share_at_least_as_harmful_as_grav']['r2'])) in report
        assert ('%.1f%% and %.1f%% of random shifts are at least as harmful as S-grav'
                % (100 * g3['share_at_least_as_harmful_as_grav']['fill_log_sd'],
                   100 * g3['share_at_least_as_harmful_as_grav']['r2'])) in report
        d = lambda rule, key, m: t[rule][key][m]['pooled']  # noqa: E731
        ratios = (d('v3', 'neg_minus_rig', 'fill_log_sd') / d('v3', 'grav_minus_rig', 'fill_log_sd'),
                  d('v3', 'neg_minus_rig', 'r2') / d('v3', 'grav_minus_rig', 'r2'))
        assert 'the negated pose is %.1f to %.1f times as bad' % (min(ratios), max(ratios)) in report
        both = summary['power_both_ways']
        assert ('read **r.y better** in %.1f%% of 200 simulations for v2 and %.1f%% for v3, and with the truth at r.y it '
                'read r.y better in %.1f%% (v2) and %.1f%% (v3)' % (
                    100 * both['v2']['truth_g_y']['r.y better'], 100 * both['v3']['truth_g_y']['r.y better'],
                    100 * both['v2']['truth_r_y']['r.y better'], 100 * both['v3']['truth_r_y']['r.y better'])) in report
        assert both['n_sims'] == 200
        e = summary['e14_gold_panos']
        assert ('%d accepted and %d declined by RampNet\'s estimator, all %d fitted here' % (
            e['status']['ok'], e['status']['declined'], e['n_fitted'])) in report
        assert ('slope %.3f (pitch) and %.3f (roll), r %.3f and %.3f, and the mean absolute two-axis difference is %.3f°'
                % (e['slope_pitch'], e['slope_roll'], e['r_pitch'], e['r_roll'], e['mae_deg'])) in report
        assert 0.4 < e['mae_deg'] / summary['tilt']['shift']['sao_paulo']['abs_dy_deg_p50'] < 0.6, 'about half'

    def test_the_fold_gap_and_the_city_clause(self, summary, report):
        """Finding 4: the largest fold-to-in-sample gap, and that every one-sided row has all cities agreeing."""
        gaps = {(n, m): e['out_of_sample']['max_gap_to_in_sample'] for n, p in summary['paired'].items()
                for m, e in p['metrics'].items() if 'out_of_sample' in e}
        worst = max(gaps, key=gaps.get)
        assert worst == ('v3_minus_A', 'fill_p90_over_p10')
        assert 'over all 36 cells, is %.4f (v3 − option A on p90/p10); on R² for v3 − option A it is %.4f' % (
            gaps[worst], gaps[('v3_minus_A', 'r2')]) in report
        assert len(gaps) * len(CITIES) == 36
        assert 'differs from the same city\'s in-sample difference by at most %.4f' % gaps[worst] in report
        for p in summary['paired'].values():
            for e in p['metrics'].values():
                if e.get('verdict') in ('first', 'second'):
                    signs = {v > 0 for v in e['cities'].values()}
                    assert len(signs) == 1 and 0 not in e['cities'].values()
        for rule in summary['tilt']['rules'].values():
            for key in ('grav_minus_rig', 'grav_minus_neg', 'neg_minus_rig', 'noise_minus_rig'):
                for e in rule[key].values():
                    if e['verdict'] != 'none':
                        assert len({v > 0 for v in e['cities'].values()}) == 1
        assert 'criterion 2\'s three-of-four clause changed no verdict either' in report

    def test_review_2_v3_sees_a_pose_sized_change_and_the_two_power_runs_agree(self, summary, report):
        """PR #254 review 2, A and D: the S-neg - S-rig row under v3, and the two estimates of one power."""
        e = summary['tilt']['rules']['v3']['neg_minus_rig']
        assert e['fill_log_sd']['interval'][0] > 0 and e['r2']['interval'][1] < 0
        assert all(v > 0 for v in e['fill_log_sd']['cities'].values()) and all(v < 0 for v in e['r2']['cities'].values())
        assert ('S-neg − S-rig excludes 0 on both metrics (fill log-sd %s [%s, %s], R² %s [%s, %s], both cities agreeing)'
                % tuple(_neg(x) for x in ('%+.4f' % e['fill_log_sd']['pooled'], '%+.4f' % e['fill_log_sd']['interval'][0],
                                          '%+.4f' % e['fill_log_sd']['interval'][1], '%+.4f' % e['r2']['pooled'],
                                          '%+.4f' % e['r2']['interval'][0], '%+.4f' % e['r2']['interval'][1]))) in report
        first = {r: summary['power'][r]['rows'][0] for r in ('v2', 'v3')}
        both = {r: summary['power_both_ways'][r]['truth_g_y']['g.y better'] for r in ('v2', 'v3')}
        assert first['v3']['multiplier'] == summary['power_both_ways']['multiplier'] == 1.0
        assert ('it reads g.y better in %.1f%% for v2, as the power-first run did, and in %.1f%% for v3 against the '
                'power-first %.1f%%' % (100 * both['v2'], 100 * both['v3'], 100 * first['v3']['power'])) in report
        assert first['v2']['power'] == both['v2']
        se = math.sqrt(first['v3']['power'] * (1 - first['v3']['power']) / first['v3']['n_sims'])
        assert 'a binomial standard error of about %.1f points on each' % (100 * se) in report
        assert abs(both['v3'] - first['v3']['power']) < 3 * math.sqrt(2) * se, 'within noise of each other'

    def test_d6_is_worded_as_these_cities(self, summary, report):
        """Finding 5: the design cannot separate provider from city, and the report says so."""
        band = summary['d6']['band']
        assert band['annapolis_minus_richmond']['point'] > band['mapillary_minus_gsv']['point']
        assert ('gap inside Mapillary (Annapolis − Richmond, +%.1f m) is larger than the gap between providers (+%.1f m)'
                % (band['annapolis_minus_richmond']['point'], band['mapillary_minus_gsv']['point'])) in report
        assert ('Richmond, the narrower of the two, %.1f m [%.1f, %.1f] against GSV\'s %.1f m [%.1f, %.1f]' % (
            band['widths']['richmond'], *band['width_intervals']['richmond'], band['widths']['gsv'],
            *band['width_intervals']['gsv'])) in report
        assert 'a per-provider width is supported' not in report

    def test_the_report_is_indexed_with_its_outcome(self):
        with open(os.path.join(REPO_ROOT, 'reports', 'README.md'), encoding='utf-8') as f:
            assert '(2026-11-22-crop-sizing-consolidation.md)' in f.read()


def summary_shift_p90():
    with open(SUMMARY_JSON, encoding='utf-8') as f:
        return json.load(f)['tilt']['shift']['sao_paulo']['abs_dy_deg_p90']


# ---------------------------------------------------------------------------------------------------------
# PR-B: the re-analysis of RampNet's tagger experiment (the plan's section 2.5). Its criteria were committed
# first: reports/plans/2026-12-08-issue-186-tagger-reanalysis-plan.md.

TAGGER_DIR = os.path.join(DATA_DIR, 'tagger')


def _brute_ap(y, s):
    """sklearn's average precision written out the long way: walk the distinct thresholds from the top, and at
    each one add (recall gained) x (precision at that threshold). Independent of the script's vectorised one."""
    pairs = sorted(zip(s, y), key=lambda p: -p[0])
    total_pos = sum(y)
    if total_pos == 0:
        return float('nan')
    ap, tp, seen, prev_recall, i = 0.0, 0, 0, 0.0, 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            tp += pairs[j][1]
            seen += 1
            j += 1
        recall = tp / total_pos
        ap += (recall - prev_recall) * (tp / seen)
        prev_recall = recall
        i = j
    return ap


def _synthetic_tagger(n_panos=12, per_pano=3, seed=7, arms=('a', 'b'), tags=None):
    """A small tagger data set in the loader's shape: rows on panos in two cities, truth for every tag with
    enough positives, logits that rank the truth imperfectly, and committed mAPs equal to the true ones."""
    tags = list(tags or cs.TAGGER_FIXED_TAGS)
    rng = np.random.default_rng(seed)
    n = n_panos * per_pano
    city = ['c%d' % (i // per_pano % 2) for i in range(n)]
    pano = ['p%d' % (i // per_pano) for i in range(n)]
    Y = (rng.random((n, len(tags))) < 0.45).astype(int)
    Y[:12, :] = 1
    data = {'uids': ['%s:%d' % (c, i) for i, c in enumerate(city)], 'city': city, 'pano_id': pano,
            'Y': Y, 'tags': tags, 'leak_free': np.array([i % 2 == 0 for i in range(n)]),
            'arms': {}}
    for k, arm in enumerate(arms):
        z = (2 * Y - 1) * (0.5 + k) + rng.normal(0, 1.5, Y.shape)
        data['arms'][arm] = {'logits': z}
    for arm in arms:
        full = cs.tagger_map(data, arm, np.ones(n, bool), tags)
        lf = cs.tagger_map(data, arm, data['leak_free'], tags)
        data['arms'][arm]['scores'] = {'subsets': {'full': {'fixed_tags': {'mAP': round(full, 6)}},
                                                   'leak_free': {'fixed_tags': {'mAP': round(lf, 6)}}}}
    return data


class TestTaggerLogic:
    """The tagger re-analysis's own logic, on hand-worked and synthetic cases whose answers are known."""

    def test_ap_groups_tied_scores_hand_worked(self):
        # Four rows, one score: one threshold, precision 2/4 at recall 1. Ranking the tie best-first gives 1.0,
        # worst-first 0.4167; tie grouping gives neither.
        assert cs.tie_grouped_ap(np.array([1, 1, 0, 0]), np.array([0.5] * 4)) == pytest.approx(0.5, abs=1e-15)
        # A positive and a negative tied at 0.8 after a positive at 0.9 and before a positive at 0.3:
        # 1/3 x 1 + 1/3 x 2/3 + 1/3 x 3/4. Untied in input order this is (1 + 1 + 3/4) / 3.
        y, s = np.array([1, 1, 0, 1, 0]), np.array([0.9, 0.8, 0.8, 0.3, 0.1])
        assert cs.tie_grouped_ap(y, s) == pytest.approx(1 / 3 + 2 / 9 + 1 / 4, abs=1e-15)
        assert cs.tie_grouped_ap(y, s) != pytest.approx((1 + 1 + 0.75) / 3)

    def test_ap_matches_the_long_way_on_random_tied_scores(self):
        rng = random.Random(186)
        for _ in range(50):
            n = rng.randint(2, 40)
            y = [rng.random() < 0.4 for _ in range(n)]
            if not any(y):
                y[0] = True
            s = [round(rng.random(), 1) for _ in range(n)]
            assert cs.tie_grouped_ap(np.array(y, int), np.array(s)) == pytest.approx(_brute_ap(y, s), abs=1e-12)

    def test_weighted_ap_is_the_ap_of_the_expanded_list(self):
        """A bootstrap replicate's AP: integer weights are copies of a row, and copies tie with each other."""
        rng = random.Random(1865)
        n = 30
        y = np.array([int(rng.random() < 0.4) for _ in range(n)])
        y[0] = 1
        s = np.array([round(rng.random(), 1) for _ in range(n)])
        W = np.array([[rng.choice((0, 0, 1, 1, 2, 3)) for _ in range(n)] for _ in range(6)])
        W[:, 0] = 1
        got = cs.tie_grouped_ap(y, s, W)
        assert got.shape == (6,)
        for b in range(6):
            yy = [int(v) for v, w in zip(y, W[b]) for _ in range(w)]
            ss = [float(v) for v, w in zip(s, W[b]) for _ in range(w)]
            assert got[b] == pytest.approx(_brute_ap(yy, ss), abs=1e-12)

    def test_ap_with_no_positive_is_undefined_not_zero(self):
        assert math.isnan(cs.tie_grouped_ap(np.array([0, 0, 0]), np.array([0.1, 0.2, 0.3])))
        W = np.array([[1, 1, 1, 0], [0, 0, 0, 1]])
        got = cs.tie_grouped_ap(np.array([0, 0, 0, 1]), np.array([0.1, 0.2, 0.3, 0.4]), W)
        assert math.isnan(got[0]) and got[1] == 1.0

    def test_the_score_is_a_float32_sigmoid_so_saturated_logits_tie(self):
        s = cs.float32_sigmoid(np.array([17.0, 40.0, 0.0, -3.0]))
        assert s[0] == s[1] == 1.0, 'float32 rounds both to 1.0; a float64 sigmoid would separate them'
        assert s[2] == 0.5
        assert s[3] == float(np.float32(1.0) / (np.float32(1.0) + np.exp(np.float32(3.0), dtype=np.float32)))
        assert s.dtype == np.float64

    def test_cross_entropy_is_stable_at_extreme_logits(self):
        z = np.array([1000.0, -1000.0, 1000.0, -1000.0, 0.3, -2.0])
        y = np.array([1, 0, 0, 1, 1, 0])
        got = cs.stable_bce(z, y)
        assert np.all(np.isfinite(got))
        assert got[0] == pytest.approx(0.0, abs=1e-300) and got[1] == pytest.approx(0.0, abs=1e-300)
        assert got[2] == pytest.approx(1000.0) and got[3] == pytest.approx(1000.0)
        assert got[4] == pytest.approx(-math.log(1 / (1 + math.exp(-0.3))), rel=1e-12)
        assert got[5] == pytest.approx(-math.log(1 - 1 / (1 + math.exp(2.0))), rel=1e-12)

    def test_label_uid_is_city_and_label_id_and_must_be_unique(self):
        rows = [{'city': 'seattle-wa', 'label_id': '9'}, {'city': 'oradell-nj', 'label_id': '9'}]
        cs.add_label_uids(rows)
        assert [r['label_uid'] for r in rows] == ['seattle-wa:9', 'oradell-nj:9']
        with pytest.raises(ValueError, match='label_uid'):
            cs.add_label_uids(rows + [{'city': 'seattle-wa', 'label_id': '9'}])
        assert cs.recurring_label_ids(rows) == (1, 1)

    def test_a_one_to_one_join_refuses_a_duplicate_or_an_unmatched_row(self):
        left = [{'k': 'a', 'x': 1}, {'k': 'b', 'x': 2}]
        right = [{'k': 'b', 'y': 3}, {'k': 'a', 'y': 4}, {'k': 'c', 'y': 5}]
        pairs = cs.join_one_to_one(left, right, 'k')
        assert [(l['x'], r['y']) for l, r in pairs] == [(1, 4), (2, 3)]
        with pytest.raises(ValueError, match='right'):
            cs.join_one_to_one(left, right + [{'k': 'a', 'y': 6}], 'k')
        with pytest.raises(ValueError, match='left'):
            cs.join_one_to_one(left + [{'k': 'a', 'x': 7}], right, 'k')
        with pytest.raises(ValueError, match='unmatched'):
            cs.join_one_to_one(left + [{'k': 'z', 'x': 8}], right, 'k')
        with pytest.raises(ValueError, match='unmatched'):
            cs.join_one_to_one(left, right, 'k', right_complete=True)

    def test_the_rare_tag_rule_leaves_out_a_tag_under_ten_positives(self):
        Y = np.zeros((40, 3), int)
        Y[:10, 0] = 1
        Y[:9, 1] = 1
        Y[:25, 2] = 1
        mask = np.ones(40, bool)
        included, excluded = cs.included_tags(Y, mask, ['a', 'b', 'c'])
        assert included == ['a', 'c'] and excluded == {'b': 9}
        mask[0] = False
        included, excluded = cs.included_tags(Y, mask, ['a', 'b', 'c'])
        assert included == ['c'] and excluded == {'a': 9, 'b': 8}

    def test_the_strata_edges(self):
        windows = np.array([8.0, 37.4999, 37.5, 69.9999, 70.0, 90.0])
        masks = cs.tagger_stratum_masks(windows)
        assert list(masks) == [name for name, _, _ in cs.TAGGER_STRATA]
        got = [next(name for name, m in masks.items() if m[i]) for i in range(len(windows))]
        lo, mid, hi = (name for name, _, _ in cs.TAGGER_STRATA)
        assert got == [lo, lo, mid, mid, hi, hi]
        assert sum(m.sum() for m in masks.values()) == len(windows)

    def test_the_window_is_croprunners_at_the_stored_y(self):
        rows = [{'pano_y': '5026', 'pano_height': '8192.0'}, {'pano_y': '3700', 'pano_height': '6656.0'}]
        for rule in ('v2', 'v3'):
            got = cs.tagger_windows(rows, rule)
            assert list(got) == [CropRunner.crop_window_fov_deg(5026.0, 8192.0, sizing_rule=rule),
                                 CropRunner.crop_window_fov_deg(3700.0, 6656.0, sizing_rule=rule)]

    def test_the_gate_refuses_an_arm_that_does_not_reproduce_before_any_stratum(self):
        data = _synthetic_tagger()
        block = cs.tagger_gate(data)
        assert set(block) == {'a', 'b'} and all(v['full']['matches'] and v['leak_free']['matches']
                                                for v in block.values())
        data['arms']['b']['scores']['subsets']['full']['fixed_tags']['mAP'] += 1e-6
        with pytest.raises(cs.TaggerGateError, match='b'):
            cs.tagger_gate(data)
        data = _synthetic_tagger()
        data['arms']['a']['scores']['subsets']['leak_free']['fixed_tags']['mAP'] -= 1e-6
        with pytest.raises(cs.TaggerGateError, match='leak'):
            cs.tagger_gate(data)

    def test_the_study_runs_the_gate_first(self, monkeypatch):
        def refuse(data):
            raise cs.TaggerGateError('gate')

        def must_not_run(*a, **k):
            raise AssertionError('a stratum was computed before the gate')
        monkeypatch.setattr(cs, 'tagger_gate', refuse)
        monkeypatch.setattr(cs, 'tagger_cell', must_not_run)
        with pytest.raises(cs.TaggerGateError):
            cs.tagger_block(TAGGER_DIR, n_boot=3)

    def test_the_sha256_check_refuses_a_changed_file(self):
        data = b'filename,logit:narrow\nx.jpg,1.0\n'
        cs.check_sha256('preds', data, hashlib.sha256(data).hexdigest())
        with pytest.raises(ValueError, match='preds'):
            cs.check_sha256('preds', data + b' ', hashlib.sha256(data).hexdigest())

    def test_a_cell_at_unit_weights_is_the_point_and_an_arm_against_itself_is_zero(self):
        data = _synthetic_tagger(arms=('a', 'b', 'a2'))
        data['arms']['a2'] = copy.deepcopy(data['arms']['a'])
        n = len(data['uids'])
        mask = np.ones(n, bool)
        tags, _ = cs.included_tags(data['Y'], mask, data['tags'])
        W = np.ones((4, n), int)
        cell = cs.tagger_cell(data, mask, W, tags, contrasts=(('a_minus_a2', 'a', 'a2'), ('a_minus_b', 'a', 'b')),
                              arms=('a', 'b', 'a2'))
        for arm in ('a', 'b'):
            assert cell['arms'][arm]['mAP']['point'] == pytest.approx(cs.tagger_map(data, arm, mask, tags), abs=1e-12)
            assert cell['arms'][arm]['mAP']['interval'] == [pytest.approx(cell['arms'][arm]['mAP']['point'])] * 2
        assert cell['contrasts']['a_minus_a2']['mAP']['interval'] == [0.0, 0.0]
        assert cell['contrasts']['a_minus_a2']['bce']['point'] == 0.0
        d = cell['contrasts']['a_minus_b']['mAP']
        assert d['point'] == pytest.approx(cell['arms']['a']['mAP']['point'] - cell['arms']['b']['mAP']['point'])
        # Review 1, should-fix 2: the cross-entropy half of the contrast is first minus second too.
        e = cell['contrasts']['a_minus_b']['bce']
        a_minus_b = cell['arms']['a']['bce']['point'] - cell['arms']['b']['bce']['point']
        assert abs(a_minus_b) > 1e-3 and e['point'] == pytest.approx(a_minus_b, abs=1e-12)
        assert e['interval'] == [pytest.approx(a_minus_b, abs=1e-12)] * 2

    def test_a_contrast_is_paired_on_the_same_replicates(self):
        """Two arms with identical logits on a resampled set differ by exactly 0 in every replicate; scored on
        independent draws they would not."""
        data = _synthetic_tagger(arms=('a', 'b'))
        data['arms']['b'] = copy.deepcopy(data['arms']['a'])
        n = len(data['uids'])
        rows = [{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])]
        W = cs.pano_bootstrap_weights(rows, 50, 3)
        mask = np.ones(n, bool)
        tags, _ = cs.included_tags(data['Y'], mask, data['tags'])
        cell = cs.tagger_cell(data, mask, W, tags, contrasts=(('a_minus_b', 'a', 'b'),), arms=('a', 'b'))
        assert cell['contrasts']['a_minus_b']['mAP']['interval'] == [0.0, 0.0]
        assert cell['arms']['a']['mAP']['interval'][0] < cell['arms']['a']['mAP']['interval'][1]

    def test_the_cross_entropy_averages_rows_and_included_tags(self):
        data = _synthetic_tagger(arms=('a',))
        n = len(data['uids'])
        mask = np.zeros(n, bool)
        mask[:20] = True
        tags = data['tags'][:3]
        cell = cs.tagger_cell(data, mask, np.ones((1, n), int), tags, contrasts=(), arms=('a',))
        cols = [data['tags'].index(t) for t in tags]
        z, y = data['arms']['a']['logits'][:20][:, cols], data['Y'][:20][:, cols]
        expected = np.mean([-math.log(1 / (1 + math.exp(-zz))) if yy else -math.log(1 - 1 / (1 + math.exp(-zz)))
                            for zz, yy in zip(z.ravel(), y.ravel())])
        assert cell['arms']['a']['bce']['point'] == pytest.approx(expected, rel=1e-12)

    def test_a_leak_free_cell_is_empty_when_an_included_tag_falls_under_ten(self):
        data = _synthetic_tagger(arms=('a', 'b'))
        n = len(data['uids'])
        mask = np.ones(n, bool)
        tags, _ = cs.included_tags(data['Y'], mask, data['tags'])
        out = cs.tagger_leak_free_cell(data, mask, np.ones((2, n), int), tags, contrasts=(('d', 'a', 'b'),),
                                       arms=('a', 'b'))
        assert out['n'] == int(data['leak_free'].sum())
        short = {t: int(data['Y'][data['leak_free'], data['tags'].index(t)].sum()) for t in tags}
        short = {t: v for t, v in short.items() if v < cs.TAGGER_MIN_POSITIVES}
        assert out['short_tags'] == short
        assert out['scored'] == (not short)
        if short:
            assert 'arms' not in out and 'contrasts' not in out
        # Force the empty case: a tag with every leak-free positive removed.
        data['Y'][data['leak_free'], 0] = 0
        out = cs.tagger_leak_free_cell(data, mask, np.ones((2, n), int), tags, contrasts=(('d', 'a', 'b'),),
                                       arms=('a', 'b'))
        assert out['scored'] is False and out['short_tags'][data['tags'][0]] == 0 and 'arms' not in out
        # And the scored case: every leak-free row a positive for every tag.
        data['Y'][data['leak_free'], :] = 1
        data['Y'][~data['leak_free'], :] = 0
        data['Y'][1, :] = 1
        data['Y'][3, :] = 0
        lf = data['leak_free'].copy()
        assert lf.sum() >= cs.TAGGER_MIN_POSITIVES
        data['Y'][np.flatnonzero(lf)[0], :] = 0
        out = cs.tagger_leak_free_cell(data, mask, np.ones((2, n), int), tags, contrasts=(('d', 'a', 'b'),),
                                       arms=('a', 'b'))
        assert out['scored'] is True and out['short_tags'] == {} and set(out['arms']) == {'a', 'b'}

    def test_the_interval_reading(self):
        assert cs.interval_reading([-0.03, -0.001]) == 'below 0'
        assert cs.interval_reading([0.001, 0.03]) == 'above 0'
        assert cs.interval_reading([-0.01, 0.0]) == 'includes 0'
        assert cs.interval_reading([0.0, 0.01]) == 'includes 0'
        # Review 1, nit 1: an interval that could not be computed is its own reading, not "includes 0".
        assert cs.interval_reading([None, None]) == 'undefined'
        assert cs.interval_reading([None, 0.01]) == 'undefined'
        # Review 2 (Gemini 1): no path hands it a NaN today (_interval drops them), but a NaN bound is undefined too.
        assert cs.interval_reading([float('nan'), -0.01]) == 'undefined'
        assert cs.interval_reading([-0.01, float('nan')]) == 'undefined'

    def test_the_plan_sentence_is_read_on_v2s_widest_stratum_seed_86(self):
        def strata(seed86, seed87):
            cells = {name: {'contrasts': {c: {'mAP': {'interval': [0.01, 0.02]}} for c, _, _ in cs.TAGGER_CONTRASTS}}
                     for name, _, _ in cs.TAGGER_STRATA}
            wide = cs.TAGGER_STRATA[-1][0]
            cells[wide]['contrasts']['fov90_minus_fov25']['mAP']['interval'] = seed86
            cells[wide]['contrasts']['fov90_s87_minus_fov25_s87']['mAP']['interval'] = seed87
            return {'v2': {'strata': cells}, 'v3': {'strata': copy.deepcopy(cells)}}
        r = cs.tagger_reading(strata([-0.05, -0.01], [-0.04, -0.002]))
        assert r['result'] == 'consistent with the data' and r['seed87_agrees'] is True
        r = cs.tagger_reading(strata([-0.05, -0.01], [-0.04, 0.01]))
        assert r['result'] == 'consistent with the data' and r['seed87_agrees'] is False
        r = cs.tagger_reading(strata([-0.05, 0.01], [-0.04, -0.01]))
        assert r['result'] == 'not supported on this test set' and r['seed87_agrees'] is True
        # v3's cells never decide it.
        s = strata([-0.05, 0.01], [-0.04, -0.01])
        s['v3']['strata'][cs.TAGGER_STRATA[-1][0]]['contrasts']['fov90_minus_fov25']['mAP']['interval'] = [-1, -0.5]
        assert cs.tagger_reading(s)['result'] == 'not supported on this test set'
        # An undefined cell supports nothing, and says so in its reading.
        r = cs.tagger_reading(strata([None, None], [None, None]))
        assert (r['result'], r['seed86'], r['seed87'], r['seed87_agrees']) == (
            'not supported on this test set', 'undefined', 'undefined', False)


@pytest.fixture(scope='module')
def tagger_provenance():
    with open(os.path.join(TAGGER_DIR, cs.TAGGER_PROVENANCE), encoding='utf-8') as f:
        return json.load(f)


@pytest.fixture(scope='module')
def tagger_data():
    return cs.load_tagger(TAGGER_DIR)


def _gz_rows(name):
    with gzip.open(os.path.join(TAGGER_DIR, name), 'rt', encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


class TestTheTaggerExtract:
    """The committed copy of RampNet's tagger outputs: what it holds, and that each file is the one its arm's
    scores file names."""

    def test_every_logits_file_is_the_one_its_scores_file_names(self, tagger_provenance):
        arms = tagger_provenance['arms']
        assert set(arms) == set(cs.TAGGER_ARMS), 'provenance.json is written with sorted keys, so compare sets'
        with gzip.open(os.path.join(TAGGER_DIR, cs.TAGGER_SPLIT_CSV), 'rb') as f:
            split_sha = hashlib.sha256(f.read()).hexdigest()
        for arm, entry in arms.items():
            with open(os.path.join(TAGGER_DIR, entry['scores_file']), encoding='utf-8') as f:
                scores = json.load(f)
            with gzip.open(os.path.join(TAGGER_DIR, entry['pred_file'] + '.gz'), 'rb') as f:
                assert hashlib.sha256(f.read()).hexdigest() == scores['pred_sha256'], arm
            assert scores['split_csv_sha256'] == split_sha, arm
            assert entry['labels_sha256'] == scores['labels_sha256'], arm

    def test_the_control_truth_is_the_file_its_scores_file_names(self, tagger_provenance):
        arms = tagger_provenance['arms']
        assert arms['control']['labels_file'] == 'analysis_out/tag_benchmark_86/hf_curbramp_labels.csv'
        assert arms['fov25_s87']['labels_file'] == arms['fov25']['labels_file']
        assert arms['fov90_s87']['labels_file'] == arms['fov90']['labels_file']
        assert len({a['labels_file'] for a in arms.values()}) == 6

    def test_the_hashes_match_provenance(self, tagger_provenance):
        assert len(tagger_provenance['rampnet_commit']) == 40
        assert tagger_provenance['extracts']
        for name, entry in tagger_provenance['extracts'].items():
            opener = gzip.open if entry['gzip'] else open
            with opener(os.path.join(TAGGER_DIR, name), 'rb') as f:
                data = f.read()
            assert hashlib.sha256(data).hexdigest() == entry['sha256'], name
            assert len(data) == entry['bytes'], name
        on_disk = set(os.listdir(TAGGER_DIR)) - {cs.TAGGER_PROVENANCE}
        assert on_disk == set(tagger_provenance['extracts'])

    def test_label_id_recurs_across_cities_so_only_label_uid_joins(self):
        cut = _gz_rows(cs.TAGGER_CUT_CSV)
        assert len(cut) == 10853
        assert tuple(cut[0]) == cs.TAGGER_CUT_COLUMNS
        assert cs.recurring_label_ids(cut) == (1045, 1170)
        assert all(r['label_uid'] == r['city'] + ':' + r['label_id'] for r in cut)
        assert len({r['label_uid'] for r in cut}) == len(cut)
        split = _gz_rows(cs.TAGGER_SPLIT_CSV)
        with pytest.raises(ValueError):
            cs.join_one_to_one([dict(r, label_id=r['label_uid'].split(':')[1]) for r in split], cut, 'label_id')
        pairs = cs.join_one_to_one(split, cut, 'label_uid')
        assert len(pairs) == len(split) == 10848

    def test_the_counts(self, tagger_data):
        split = _gz_rows(cs.TAGGER_SPLIT_CSV)
        assert collections_counter(r['split'] for r in split) == {'train': 8666, 'test': 2182}
        assert len(tagger_data['uids']) == 2182 and len(set(tagger_data['pano_id'])) == 1868
        assert int(tagger_data['leak_free'].sum()) == 957
        truth = _gz_rows(cs.TAGGER_TRUTH_CSV)
        assert len(truth) == 6 * 2182
        assert tuple(truth[0]) == cs.TAGGER_TRUTH_COLUMNS
        assert sorted(tagger_data['uids']) == tagger_data['uids']

    def test_every_label_file_agrees_on_the_test_rows_truth(self):
        truth = _gz_rows(cs.TAGGER_TRUTH_CSV)
        by_uid = {}
        for r in truth:
            by_uid.setdefault(r['label_uid'], set()).add(tuple(r[t] for t in cs.TAGGER_ALL_TAGS) + (r['pano_in_train'],))
        assert len(by_uid) == 2182 and all(len(v) == 1 for v in by_uid.values())

    def test_the_logits_reproduce_every_committed_map_to_6_dp(self, tagger_data):
        """The plan's gate, on the committed data: full-test and leak-free mAP of all eight arms."""
        block = cs.tagger_gate(tagger_data)
        assert list(block) == list(cs.TAGGER_ARMS)
        assert all(v['full']['matches'] and v['leak_free']['matches'] for v in block.values())
        assert block['fov90']['full']['committed'] == 0.280352


def collections_counter(values):
    out = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


@pytest.mark.skipif(not os.environ.get('RAMPNET_ROOT'),
                    reason='set RAMPNET_ROOT to a RampNet checkout to regenerate the tagger extract')
def test_the_tagger_extract_reproduces_from_rampnet(tagger_provenance):
    """`tagger-extract` against a RampNet checkout at the tagger provenance's commit rebuilds every file, compared
    uncompressed for the gzipped ones (gzip bytes can differ between zlib builds). Reads committed blobs only."""
    import subprocess
    root = os.environ['RAMPNET_ROOT']
    head = subprocess.run(['git', '-C', root, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    if head != tagger_provenance['rampnet_commit']:
        pytest.skip('RAMPNET_ROOT is at %s, not the committed %s' % (head[:7], tagger_provenance['rampnet_commit'][:7]))
    files = cs.build_tagger_extract(root)
    assert set(files) == set(tagger_provenance['extracts']) | {cs.TAGGER_PROVENANCE}
    for name, data in files.items():
        opener = gzip.open if name.endswith('.gz') else open
        with opener(os.path.join(TAGGER_DIR, name), 'rb') as f:
            mine = f.read()
        assert mine == (gzip.decompress(data) if name.endswith('.gz') else data), name


class TestTheTaggerArtifact:

    def test_the_tagger_blocks_are_in_the_artifact_and_regenerate(self, summary, regenerated):
        for key in ('tagger', 'tagger_census_all', 'tagger_census_test'):
            assert key in summary and key in regenerated[0], key
        assert summary['tagger']['gate'] == regenerated[0]['tagger']['gate']

    def test_the_tagger_inputs_are_the_committed_extract(self, summary, tagger_provenance):
        hashes = summary['meta']['tagger_inputs_sha256']
        assert set(hashes) == set(tagger_provenance['extracts'])
        for name, sha in hashes.items():
            assert tagger_provenance['extracts'][name]['sha256'] == sha, name

    def test_the_populations(self, summary):
        pops = summary['populations']
        assert pops['tagger_all']['n'] == 10848 and pops['tagger_test']['n'] == 2182
        assert summary['tagger_census_all']['n'] == 10848 and summary['tagger_census_test']['n'] == 2182
        assert pops['tagger_all']['covers'] == ['tagger_census_all']
        assert set(pops['tagger_test']['covers']) == {'tagger', 'tagger_census_test'}

    def test_every_stratum_lists_what_it_left_out(self, summary):
        for rule in ('v2', 'v3'):
            for name, cell in summary['tagger']['rules'][rule]['strata'].items():
                assert set(cell['included']) | set(cell['excluded']) == set(cs.TAGGER_FIXED_TAGS), (rule, name)
                assert all(v < cs.TAGGER_MIN_POSITIVES for v in cell['excluded'].values())
                assert all(cell['positives'][t] >= cs.TAGGER_MIN_POSITIVES for t in cell['included'])
        n = {rule: sum(c['n'] for c in summary['tagger']['rules'][rule]['strata'].values()) for rule in ('v2', 'v3')}
        assert n == {'v2': 2182, 'v3': 2182}


def _d(e):
    """A contrast as the report writes it: signed point and interval, minus signs typographic."""
    return ('%+.4f [%+.4f, %+.4f]' % (e['point'], *e['interval'])).replace('-', '−')


class TestTheTaggerReport:
    """Section 5.11's prose, the Outcome bullet and question 2's answer, transcribed from the artifact."""

    def test_the_counts(self, summary, report):
        t = summary['tagger']
        assert 'The test set is {:,} labels on {:,} panos in ten cities, all GSV; {:,} of them are leak-free'.format(
            t['n_test'], t['n_panos'], t['n_leak_free']) in report
        assert len(t['cities']) == 10
        census = summary['tagger_census_test']
        assert 'v2 cuts 70° or wider for %d of the {:,} test labels; v3 for %d.'.format(census['n']) % (
            census['v2']['strata']['70_and_wider']['n'], census['v3']['strata']['70_and_wider']['n']) in report
        assert 'so a join on `label_id` alone would cross-match 1,170 rows' in report
        assert '1,045 `label_id` values recur across cities' in report

    def test_the_reading(self, summary, report):
        t = summary['tagger']
        r = t['reading']
        assert (r['result'], r['seed86'], r['seed87'], r['seed87_agrees']) == (
            'consistent with the data', 'below 0', 'includes 0', False)
        wide = t['rules']['v2']['strata']['70_and_wider']['contrasts']
        s86, s87 = _d(wide['fov90_minus_fov25']['mAP']), _d(wide['fov90_s87_minus_fov25_s87']['mAP'])
        assert 'That interval is %s, below 0, so the sentence is **consistent with the data**.' % s86 in report
        assert '**does not agree**: %s includes 0.' % s87 in report
        assert 'is **consistent with the data** for seed 86 (%s mAP %s, %d test labels)' % (
            s86.split(' ')[0], s86.split(' ', 1)[1], t['rules']['v2']['strata']['70_and_wider']['n']) in report
        assert 'The seed-87 pair does not agree (%s)' % s87 in report
        assert "seed 86's fixed-90° tagger scores below its fixed-25° one (%s)" % s86 in report
        assert r['sentence'] in report.replace('*', '')

    def test_the_description(self, summary, report):
        t = summary['tagger']
        every = t['all']['contrasts']
        v2 = t['rules']['v2']['strata']
        assert 'below 0 on all test rows (%s)' % _d(every['fov90_minus_fov25']['mAP']) in report
        assert "where v2 cuts its narrowest windows (%s)" % _d(v2['below_37.5']['contrasts']['fov90_minus_fov25']['mAP']) in report
        below = {k: v2['below_37.5']['contrasts'][k]['mAP']['point'] for k in ('fov90_minus_fov25', 'fov90_s87_minus_fov25_s87')}
        wide = {k: v2['70_and_wider']['contrasts'][k]['mAP']['point'] for k in below}
        assert max(wide.values()) < 0 and max(below.values()) < 0, 'the sentence writes them without a sign'
        assert ('seed 86 %.4f there against %.4f below 37.5°, seed 87 %.4f against %.4f' % (
            wide['fov90_minus_fov25'], below['fov90_minus_fov25'], wide['fov90_s87_minus_fov25_s87'],
            below['fov90_s87_minus_fov25_s87'])).replace('-', '−') in report
        # every cell but v3's widest reads fov90 - fov25 below 0
        cells = [t['all']] + [t['rules'][r]['strata'][n] for r in ('v2', 'v3') for n, _, _ in cs.TAGGER_STRATA]
        readings = [c['contrasts']['fov90_minus_fov25']['mAP']['reading'] for c in cells]
        assert readings == ['below 0'] * 6 + ['includes 0']
        assert '(fov25px57 − fov90 %s)' % _d(every['fov25px57_minus_fov90']['mAP']) in report
        assert "In v2's ≥ 70° stratum that contrast is %s" % _d(v2['70_and_wider']['contrasts']['fov25px57_minus_fov90']['mAP']) in report
        assert 'fov50 has a lower mAP than fov25 on all test rows (%s) and a lower, better cross-entropy (%s)' % (
            _d(every['fov50_minus_fov25']['mAP']), _d(every['fov50_minus_fov25']['bce'])) in report
        assert "seed 86's fov90 is far worse on cross-entropy than fov25 (%s) where seed 87's is not distinguishable (%s)" % (
            _d(every['fov90_minus_fov25']['bce']), _d(every['fov90_s87_minus_fov25_s87']['bce'])) in report
        c = t['all']['arms']['control']['mAP']
        assert 'control on all test rows: %.4f [%.4f, %.4f]' % (c['point'], *c['interval']) in report

    def test_the_leak_free_cell_of_the_reading_is_empty(self, summary, report):
        lf = summary['tagger']['rules']['v2']['strata']['70_and_wider']['leak_free']
        assert not lf['scored']
        assert 'its %d leak-free labels cannot be scored (%s)' % (
            lf['n'], ', '.join('%s %d' % kv for kv in lf['short_tags'].items())) in report

    def test_the_criteria_commit_is_named(self, report):
        assert 'commit `%s`' % cs.TAGGER_CRITERIA_COMMIT[:7] in report
        assert cs.TAGGER_CRITERIA_FILE.replace('reports/', '') in report

    def test_the_thin_tags_beside_the_reading(self, summary, report):
        """Review 1, nit 4: the per-tag figures beside the reading, from the artifact's per-tag APs."""
        cell = summary['tagger']['rules']['v2']['strata']['70_and_wider']
        arms, pos = cell['arms'], cell['positives']
        diff = {t: arms['fov90']['ap'][t] - arms['fov25']['ap'][t] for t in cell['included']}
        thin = sorted(t for t in cell['included'] if pos[t] < 25)
        assert thin == ['not-enough-landing-space', 'pooled-water'] and {pos[t] for t in thin} == {11}
        assert len(cell['included']) == 6 and max(diff, key=lambda t: abs(diff[t])) == 'pooled-water'
        big = [t for t in cell['included'] if pos[t] >= 25]
        s87 = np.mean([arms['fov90_s87']['ap'][t] - arms['fov25_s87']['ap'][t] for t in big])
        assert ("fov90 − fov25 AP %.4f of the six differences' sum of %.4f" % (
            diff['pooled-water'], sum(diff.values()))).replace('-', '−') in report
        assert ('the point is %.4f for seed 86 and %.4f for seed 87' % (np.mean([diff[t] for t in big]), s87)).replace('-', '−') in report

    def test_the_seed_check_is_quoted_from_its_output(self, report):
        """Review 1, nit 2: the one reading that changes with the seed, from the committed seed check."""
        with open(os.path.join(DATA_DIR, 'review1', 'tagger_seed_check.out.txt'), encoding='utf-8') as f:
            lines = [l.split() for l in f if l.strip()]
        px = {int(l[1]): ' '.join(l[-2:]) for l in lines if 'fov25px122_minus_fov50' in l}
        assert px[1] == 'includes 0' and all(px[s] == 'above 0' for s in (2, 3, 4, 5))
        reading = [l for l in lines if 'fov90_minus_fov25' in l]
        assert len(reading) == 6 and all(l[-2:] == ['below', '0'] for l in reading)
        seed87 = [l for l in lines if 'fov90_s87_minus_fov25_s87' in l]
        assert len(seed87) == 6 and all(l[-2:] == ['includes', '0'] for l in seed87)
        assert 'reads "includes 0" at seed 1 and "above 0" at seeds 2 to 5' in report

    def test_the_mutation_record_is_cited_with_its_count(self, report):
        with open(os.path.join(DATA_DIR, 'mutation_check', 'mutants_tagger.out.txt'), encoding='utf-8') as f:
            last = f.read().strip().splitlines()[-1]
        killed, total = (int(x) for x in last.replace('killed ', '').split(' of '))
        assert '(%d of %d killed' % (killed, total) in report and killed == total

    def test_every_tagger_mutant_still_applies_and_is_recorded(self):
        """Review 2, nit B: the harness itself. Each tagger mutant's text occurs once in the study script (the
        harness refuses otherwise, so a stale mutant would stop the run, not pass silently), every name is
        distinct, and the record holds one verdict line per mutant."""
        import ast
        harness = os.path.join(DATA_DIR, 'mutation_check', 'run_mutants.py')
        with open(harness, encoding='utf-8') as f:
            tree = ast.parse(f.read())
        mutants = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                       and getattr(node.targets[0], 'id', None) == 'TAGGER_MUTANTS')
        with open(cs.__file__, encoding='utf-8') as f:
            script = f.read()
        assert [name for name, old, _, _ in mutants if script.count(old) != 1] == []
        names = [name.split(' ')[0] for name, _, _, _ in mutants]
        assert len(set(names)) == len(names)
        with open(os.path.join(DATA_DIR, 'mutation_check', 'mutants_tagger.out.txt'), encoding='utf-8') as f:
            recorded = [l.split(' ')[0] for l in f.read().splitlines()[1:-1]]
        assert recorded == names


# ---------------------------------------------------------------------------------------------------------
# Review 1 of PR-B: the extract builder's and the loader's refusals, and the code above `tagger_cell`, on
# synthetic inputs whose answers are known (so a mutant there fails here, not only in the regeneration test).

FAKE_DEPRESSIONS = (10.0, 16.0, 20.0, 27.0, 32.0)
# Which stratum each depression falls in, by rule: v2 reaches 37.5° from 17.24° and 70° from 24.54°; v3 from
# 15.33° and 29.48° (the pilot's probe_strata). Pinned against CropRunner in test_the_fake_depressions_straddle.
FAKE_STRATUM = {'v2': {10.0: 'below_37.5', 16.0: 'below_37.5', 20.0: '37.5_to_70', 27.0: '70_and_wider',
                       32.0: '70_and_wider'},
                'v3': {10.0: 'below_37.5', 16.0: '37.5_to_70', 20.0: '37.5_to_70', 27.0: '37.5_to_70',
                       32.0: '70_and_wider'}}
FAKE_ARM_LABELS = {'control': 0, 'fov25': 1, 'fov50': 2, 'fov90': 3, 'fov25_s87': 1, 'fov90_s87': 3,
                   'fov25px57': 4, 'fov25px122': 5}


def _csv_text(columns, rows):
    out = io.StringIO()
    w = csv.writer(out, lineterminator='\n')
    w.writerow(columns)
    for r in rows:
        w.writerow([r[c] for c in columns])
    return out.getvalue().encode('utf-8')


def _fake_rampnet(n_panos=80, seed=11):
    """RampNet's tagger outputs in miniature, as `git show` would serve them: {path: bytes}, plus what the test
    needs to know ({'depression': {label_uid: deg}, 'panos': {label_uid: pano_id}}). Two cities whose label_ids
    overlap, panos with one or two test labels, some test panos carrying a train label (not leak-free), one
    depression per pano from FAKE_DEPRESSIONS, eight arms whose committed mAPs are their own."""
    rng = np.random.default_rng(seed)
    h = 8192.0
    cut, split, test = [], [], []
    for p in range(n_panos):
        city = ('alpha', 'beta')[p % 2]
        pano = 'P%03d' % p
        dep = FAKE_DEPRESSIONS[(p // 2) % len(FAKE_DEPRESSIONS)]
        y = '%.1f' % (h / 2 + dep / 180.0 * h)
        n_test = 2 if p % 3 == 0 else 1
        labels = [('test', (p // 2) * 3 + j) for j in range(n_test)]
        if p % 4 == 1:
            labels.append(('train', (p // 2) * 3 + 2))
        for split_name, lid in labels:
            row = {'city': city, 'label_id': str(lid), 'label_uid': '%s:%d' % (city, lid), 'pano_id': pano,
                   'hf_split': split_name, 'pano_y': y, 'pano_width': '16384', 'pano_height': '8192', 'pitch': '0.1'}
            cut.append(row)
            split.append(row)
            if split_name == 'test':
                test.append(dict(row, dep=dep, in_train='True' if p % 4 == 1 else 'False'))
    for i in range(10):  # train-only panos
        row = {'city': 'alpha', 'label_id': str(1000 + i), 'label_uid': 'alpha:%d' % (1000 + i), 'pano_id': 'T%d' % i,
               'hf_split': 'train', 'pano_y': '5000.0', 'pano_width': '16384', 'pano_height': '8192', 'pitch': '0.0'}
        cut.append(row)
        split.append(row)
    n = len(test)
    Y = (rng.random((n, len(cs.TAGGER_ALL_TAGS))) < 0.45).astype(int)
    lf = np.array([t['in_train'] == 'False' for t in test])
    Y[np.flatnonzero(lf)[:3], :] = 1  # every tag has a positive among the leak-free rows
    blobs = {cs.TAGGER_SRC + 'cut_input.csv': _csv_text(
        ('city', 'label_id', 'pano_id', 'hf_split', 'pano_y', 'pano_width', 'pano_height', 'pitch'), cut)}
    split_raw = _csv_text(('city', 'label_id', 'label_uid', 'hf_split'), split)
    blobs[cs.TAGGER_SRC + 'split_common.csv'] = split_raw
    names = {}
    for k, path in enumerate(cs.TAGGER_LABEL_FILES):
        names[k] = ['f%d_%s.jpg' % (k, t['label_uid'].replace(':', '_')) for t in test]
        rows = [dict({'filename': names[k][i], 'city': t['city'], 'label_id': t['label_id'],
                      'label_uid': t['label_uid'], 'pano_id': t['pano_id']},
                     **{tag: str(Y[i, j]) for j, tag in enumerate(cs.TAGGER_ALL_TAGS)}) for i, t in enumerate(test)]
        blobs[path] = _csv_text(('filename', 'city', 'label_id', 'label_uid', 'pano_id') + cs.TAGGER_ALL_TAGS, rows)
    fixed = [cs.TAGGER_ALL_TAGS.index(t) for t in cs.TAGGER_FIXED_TAGS]
    for a, (arm, stem) in enumerate(cs.TAGGER_ARMS.items()):
        k = FAKE_ARM_LABELS[arm]
        z = (2 * Y[:, fixed] - 1) * (0.4 + 0.15 * a) + rng.normal(0, 1.3, (n, len(fixed)))
        z = np.array([[float('%.5f' % v) for v in row] for row in z])
        pred_file = stem + '_test_predictions.csv'
        pred_raw = _csv_text(('filename',) + tuple('logit:' + t for t in cs.TAGGER_FIXED_TAGS),
                             [dict({'filename': names[k][i]}, **{'logit:' + t: '%.5f' % z[i, j]
                                                                 for j, t in enumerate(cs.TAGGER_FIXED_TAGS)})
                              for i in range(n)])
        probs = cs.float32_sigmoid(z)
        maps = {}
        for subset, mask in (('full', np.ones(n, bool)), ('leak_free', lf)):
            maps[subset] = round(float(np.mean([cs.tie_grouped_ap(Y[mask][:, c], probs[mask][:, j])
                                                for j, c in enumerate(fixed)])), 6)
        blobs[cs.TAGGER_SRC + pred_file] = pred_raw
        blobs[cs.TAGGER_SRC + stem + '_per_label.csv'] = _csv_text(
            ('filename', 'city', 'label_id', 'pano_in_train'),
            [{'filename': names[k][i], 'city': t['city'], 'label_id': t['label_id'], 'pano_in_train': t['in_train']}
             for i, t in enumerate(test)])
        blobs[cs.TAGGER_SRC + stem + '_scores.json'] = json.dumps({
            'pred_file': pred_file, 'pred_sha256': hashlib.sha256(pred_raw).hexdigest(),
            'split_csv_sha256': hashlib.sha256(split_raw).hexdigest(),
            'labels_sha256': hashlib.sha256(blobs[cs.TAGGER_LABEL_FILES[k]]).hexdigest(),
            'subsets': {s: {'fixed_tags': {'mAP': m}} for s, m in maps.items()}}).encode('utf-8')
    known = {'depression': {t['label_uid']: t['dep'] for t in test}, 'panos': {t['label_uid']: t['pano_id'] for t in test},
             'n_split': len(split)}
    return blobs, known


def _build_fake(monkeypatch, blobs):
    monkeypatch.setattr(cs, '_git_head', lambda root: 'f' * 40)
    monkeypatch.setattr(cs, '_git_show', lambda root, rev, path: blobs[path])
    return cs.build_tagger_extract('fake-rampnet')


def _rescore(blobs, stem, **fields):
    path = cs.TAGGER_SRC + stem + '_scores.json'
    scores = json.loads(blobs[path].decode('utf-8'))
    scores.update(fields)
    blobs[path] = json.dumps(scores).encode('utf-8')


@pytest.fixture
def fake_extract(monkeypatch, tmp_path):
    """The fake RampNet run through `tagger-extract` into a directory, and what is known about it."""
    blobs, known = _fake_rampnet()
    out = tmp_path / 'tagger'
    cs.write_extract(_build_fake(monkeypatch, blobs), str(out))
    return str(out), known


def _rewrite_gz_csv(path, change):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as f:
        rows = list(csv.DictReader(f))
        columns = list(rows[0])
    change(rows)
    with open(path, 'wb') as f:
        f.write(cs.gzip_bytes(_csv_text(columns, rows)))


class TestTheTaggerRefusals:
    """Review 1, should-fix 1: every refusal the criteria promise, handed an input it must refuse."""

    def test_the_fake_extract_builds_and_loads(self, fake_extract):
        tagger_dir, known = fake_extract
        data = cs.load_tagger(tagger_dir)
        assert data['uids'] == sorted(known['depression'])
        assert len({u.split(':')[1] for u in data['uids']}) < len(data['uids']), 'label_ids must recur across cities'
        assert 0 < int(data['leak_free'].sum()) < len(data['uids'])
        assert set(cs.tagger_gate(data)) == set(cs.TAGGER_ARMS)

    def test_the_builder_refuses_logits_that_do_not_hash(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_SRC + 'train_fov90_final_test_predictions.csv'
        blobs[path] = blobs[path].replace(b'\n', b'\n ', 1)
        with pytest.raises(ValueError, match='fov90 predictions'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_a_split_that_does_not_hash(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        blobs[cs.TAGGER_SRC + 'split_common.csv'] += b'beta,999,beta:999,test\n'
        with pytest.raises(ValueError, match='split_common'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_an_arm_whose_labels_hash_matches_no_file(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        _rescore(blobs, 'train_fov25px57_final', labels_sha256='0' * 64)
        with pytest.raises(ValueError, match='fov25px57: no labels file'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_labels_files_that_disagree_on_a_truth(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_LABEL_FILES[3]  # fov90's and fov90_s87's
        lines = blobs[path].decode('utf-8').split('\n')
        cells = lines[1].split(',')
        cells[-1] = '1' if cells[-1] == '0' else '0'  # tactile-warning on the first row
        lines[1] = ','.join(cells)
        blobs[path] = '\n'.join(lines).encode('utf-8')
        new = hashlib.sha256(blobs[path]).hexdigest()
        for stem in ('train_fov90_final', 'train_fov90_s87_final'):
            _rescore(blobs, stem, labels_sha256=new)
        with pytest.raises(ValueError, match='disagree on the truth'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_a_per_label_row_for_another_label(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_SRC + 'train_fov50_final_per_label.csv'
        lines = blobs[path].decode('utf-8').split('\n')
        cells = lines[1].split(',')
        cells[1] = 'beta' if cells[1] == 'alpha' else 'alpha'
        lines[1] = ','.join(cells)
        blobs[path] = '\n'.join(lines).encode('utf-8')
        with pytest.raises(ValueError, match='names two labels'):
            _build_fake(monkeypatch, blobs)

    def test_the_loader_refuses_logits_that_do_not_hash(self, fake_extract):
        tagger_dir, _ = fake_extract
        path = os.path.join(tagger_dir, 'train_fov50_final_test_predictions.csv.gz')

        def change(rows):
            key = 'logit:' + cs.TAGGER_FIXED_TAGS[0]
            rows[0][key] = '%.5f' % (float(rows[0][key]) + 1.0)
        _rewrite_gz_csv(path, change)
        with pytest.raises(ValueError, match='fov50 predictions'):
            cs.load_tagger(tagger_dir)

    @pytest.mark.parametrize('column', [cs.TAGGER_FIXED_TAGS[2], 'pano_in_train'])
    def test_the_loader_refuses_arms_that_disagree_on_a_test_row(self, fake_extract, column):
        tagger_dir, _ = fake_extract

        def change(rows):
            row = next(r for r in rows if r['labels_file'] == cs.TAGGER_LABEL_FILES[3])
            row[column] = {'0': '1', '1': '0', 'True': 'False', 'False': 'True'}[row[column]]
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_TRUTH_CSV), change)
        with pytest.raises(ValueError, match="fov90: its test rows, truth or leak-free flags differ from control's"):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_test_row_on_another_pano_in_cut_input(self, fake_extract):
        tagger_dir, known = fake_extract
        uid = sorted(known['panos'])[0]

        def change(rows):
            next(r for r in rows if r['label_uid'] == uid)['pano_id'] = 'P999'
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_CUT_CSV), change)
        with pytest.raises(ValueError, match='pano or city differs'):
            cs.load_tagger(tagger_dir)


class TestTheTaggerStudyOnSyntheticInputs:
    """Review 1, should-fix 2: what `tagger_block`, `tagger_stratum`, `tagger_leak_free_cell`, `tagger_cell` and
    `tagger_census` add above the leaf functions, each on an input whose answer is known."""

    def test_the_fake_depressions_straddle_the_strata_edges(self):
        for rule, strata in FAKE_STRATUM.items():
            for dep, name in strata.items():
                window = CropRunner.crop_window_fov_deg(4096.0 + dep / 180.0 * 8192.0, 8192.0, sizing_rule=rule)
                lo, hi = next((lo, hi) for n, lo, hi in cs.TAGGER_STRATA if n == name)
                assert lo <= window < hi, (rule, dep, window)

    def test_each_rule_cuts_its_own_strata(self, fake_extract):
        tagger_dir, known = fake_extract
        t = cs.tagger_block(tagger_dir, n_boot=20)['tagger']
        for rule in cs.TAGGER_RULES:
            expected = {name: 0 for name, _, _ in cs.TAGGER_STRATA}
            for dep in known['depression'].values():
                expected[FAKE_STRATUM[rule][dep]] += 1
            assert {name: c['n'] for name, c in t['rules'][rule]['strata'].items()} == expected, rule
        assert t['rules']['v2']['strata']['70_and_wider']['n'] != t['rules']['v3']['strata']['70_and_wider']['n']

    def test_the_bootstrap_resamples_panos_within_city(self, fake_extract, monkeypatch):
        tagger_dir, _ = fake_extract
        calls = []
        original = cs.pano_bootstrap_weights

        def spy(rows, n_boot, seed):
            W = original(rows, n_boot, seed)
            calls.append((rows, n_boot, seed, W))
            return W
        monkeypatch.setattr(cs, 'pano_bootstrap_weights', spy)
        cs.tagger_block(tagger_dir, n_boot=30)
        data = cs.load_tagger(tagger_dir)
        (rows, n_boot, seed, W), = calls
        assert (n_boot, seed) == (30, cs.TAGGER_BOOT_SEED)
        assert rows == [{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])]
        by_pano = {}
        for i, p in enumerate(data['pano_id']):
            by_pano.setdefault(p, []).append(i)
        shared = [cols for cols in by_pano.values() if len(cols) > 1]
        assert shared, 'the fake must have panos with two test labels'
        for cols in shared:
            assert all(np.array_equal(W[:, cols[0]], W[:, c]) for c in cols[1:])

    def test_the_census_is_nearest_rank_and_shares_of_the_rows(self):
        deps = [2.0, 5.0, 8.0, 11.0, 14.0, 16.0, 18.0, 21.0, 26.0, 33.0]
        rows = [{'pano_y': 4096.0 + d / 180.0 * 8192.0, 'pano_height': 8192.0} for d in deps]
        census = cs.tagger_census(rows)
        assert census['n'] == 10
        for rule in cs.TAGGER_RULES:
            windows = sorted(CropRunner.crop_window_fov_deg(r['pano_y'], 8192.0, sizing_rule=rule) for r in rows)
            assert len(set(windows)) == 10
            # nearest rank on 10 values: index round(q / 100 * 9), so p10 is the 2nd, p50 the 5th, p90 the 9th
            got = census[rule]
            assert (got['window_deg_p10'], got['window_deg_p50'], got['window_deg_p90']) == (
                windows[1], windows[4], windows[8])
            masks = cs.tagger_stratum_masks(windows)
            for name, m in masks.items():
                assert got['strata'][name] == {'n': int(m.sum()), 'share': cs.num(m.sum() / 10)}
            assert sum(s['n'] for s in got['strata'].values()) == 10

    def test_a_stratum_scores_only_its_included_tags(self):
        data = _synthetic_tagger(arms=tuple(cs.TAGGER_ARMS))
        n = len(data['uids'])
        mask = np.zeros(n, bool)
        mask[:24] = True
        rare = data['tags'][5]
        data['Y'][:24, 5] = 0
        data['Y'][:3, 5] = 1  # three positives in the stratum, many outside it
        W = np.ones((2, n), int)
        cell = cs.tagger_stratum(data, mask, W)
        assert cell['excluded'] == {rare: 3} and rare not in cell['included']
        for arm in cs.TAGGER_ARMS:
            assert list(cell['arms'][arm]['ap']) == cell['included']
            assert cell['arms'][arm]['mAP']['point'] == pytest.approx(
                cs.tagger_map(data, arm, mask, cell['included']), abs=1e-12)
        assert rare not in cell['leak_free']['positives']

    def test_a_leak_free_cell_counts_only_the_strata_rows(self):
        data = _synthetic_tagger(arms=('a',), tags=['t0', 't1'])
        n = len(data['uids'])
        mask = np.zeros(n, bool)
        mask[:20] = True
        data['leak_free'] = np.zeros(n, bool)
        data['leak_free'][:10] = True
        data['leak_free'][20:] = True
        data['Y'][:, 0] = 0
        data['Y'][:5, 0] = 1     # 5 leak-free positives inside the stratum
        data['Y'][10:, 0] = 1    # 10 more inside (not leak-free) and every row outside
        data['Y'][:, 1] = 1
        cell = cs.tagger_leak_free_cell(data, mask, np.ones((1, n), int), ['t0', 't1'], contrasts=(), arms=('a',))
        assert (cell['n'], cell['short_tags'], cell['scored']) == (10, {'t0': 5}, False)
        assert cell['positives'] == {'t0': 5, 't1': 10}

    def test_a_cells_point_is_the_unweighted_one_whatever_the_replicates(self):
        data = _synthetic_tagger(arms=('a', 'b'))
        n = len(data['uids'])
        mask = np.ones(n, bool)
        tags, _ = cs.included_tags(data['Y'], mask, data['tags'])
        W = cs.pano_bootstrap_weights([{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])], 25, 5)
        cell = cs.tagger_cell(data, mask, W, tags, contrasts=(('a_minus_b', 'a', 'b'),), arms=('a', 'b'))
        cols = [data['tags'].index(t) for t in tags]
        for arm in ('a', 'b'):
            assert cell['arms'][arm]['mAP']['point'] == pytest.approx(cs.tagger_map(data, arm, mask, tags), abs=1e-12)
            # Review 2 (G8a, Gemini 9): the cross-entropy point too is the unweighted mean, not the replicates'.
            z, y = data['arms'][arm]['logits'][mask][:, cols], data['Y'][mask][:, cols]
            expected = float(np.mean(np.maximum(z, 0) - z * y + np.log1p(np.exp(-np.abs(z)))))
            assert cell['arms'][arm]['bce']['point'] == pytest.approx(expected, rel=1e-12)

    def test_a_cross_entropy_replicate_is_the_mean_over_its_expanded_list(self):
        data = _synthetic_tagger(arms=('a',))
        n = len(data['uids'])
        mask = np.ones(n, bool)
        mask[-4:] = False
        tags = data['tags'][:4]
        weights = np.array([i % 4 for i in range(n)])
        cell = cs.tagger_cell(data, mask, weights[None, :], tags, contrasts=(), arms=('a',))
        cols = [data['tags'].index(t) for t in tags]
        keep = np.flatnonzero(mask)
        expanded = np.repeat(keep, weights[keep])
        z, y = data['arms']['a']['logits'][expanded][:, cols], data['Y'][expanded][:, cols]
        expected = float(np.mean(np.maximum(z, 0) - z * y + np.log1p(np.exp(-np.abs(z)))))
        assert cell['arms']['a']['bce']['interval'] == [pytest.approx(expected, rel=1e-12)] * 2


# ---------------------------------------------------------------------------------------------------------
# Review 2 of PR-B: the refusals review 1's round left untested (N1-N10, N12), and the wiring of the scored
# leak-free cell, `tagger_stratum`'s counts and `tagger_block` (S1-S18, S25, S26, G8a), on synthetic inputs.

def _first_test_uid(tagger_dir):
    with gzip.open(os.path.join(tagger_dir, cs.TAGGER_TRUTH_CSV), 'rt', encoding='utf-8', newline='') as f:
        return sorted(r['label_uid'] for r in csv.DictReader(f))[0]


def _relabel(row, city, label_id):
    row.update({'city': city, 'label_id': label_id, 'label_uid': '%s:%s' % (city, label_id)})


class TestTheTaggerRefusalsReview2:
    """Every refusal the builder and the loader raise themselves, each handed an input it must refuse."""

    def test_the_loader_refuses_an_extract_with_another_arm_set(self, fake_extract):
        tagger_dir, _ = fake_extract
        path = os.path.join(tagger_dir, cs.TAGGER_PROVENANCE)
        with open(path, encoding='utf-8') as f:
            provenance = json.load(f)
        provenance['arms']['fov120'] = dict(provenance['arms']['fov50'])
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(provenance, f)
        with pytest.raises(ValueError, match="not the plan's"):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_split_that_does_not_hash(self, fake_extract):
        tagger_dir, _ = fake_extract
        # Two rows swapped: the same labels, so only the hash can see it.
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_SPLIT_CSV), lambda rows: rows.insert(0, rows.pop(1)))
        with pytest.raises(ValueError, match=r'split_common\.csv \(control\)'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_truth_row_no_prediction_matches(self, fake_extract):
        tagger_dir, _ = fake_extract

        def change(rows):
            extra = dict(next(r for r in rows if r['labels_file'] == cs.TAGGER_LABEL_FILES[2]), filename='extra.jpg')
            rows.append(extra)
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_TRUTH_CSV), change)
        with pytest.raises(ValueError, match='right rows unmatched'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_pano_in_train_that_is_not_true_or_false(self, fake_extract):
        tagger_dir, _ = fake_extract

        def change(rows):
            next(r for r in rows if r['labels_file'] == cs.TAGGER_LABEL_FILES[0])['pano_in_train'] = 'yes'
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_TRUTH_CSV), change)
        with pytest.raises(ValueError, match='control: pano_in_train is not True/False'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_arms_that_cover_other_labels(self, fake_extract):
        tagger_dir, _ = fake_extract
        uid = _first_test_uid(tagger_dir)
        city, label_id = uid.split(':')

        def change(rows):
            # fov90's copy of the first label names another one that sorts in the same place, truth unchanged
            _relabel(next(r for r in rows if r['labels_file'] == cs.TAGGER_LABEL_FILES[3] and r['label_uid'] == uid),
                     city, label_id + 'a')
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_TRUTH_CSV), change)
        with pytest.raises(ValueError, match="fov90: its test rows, truth or leak-free flags differ from control's"):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_label_uid_that_is_not_city_and_label_id(self, fake_extract):
        tagger_dir, _ = fake_extract
        uid = _first_test_uid(tagger_dir)

        def change(rows):
            for r in rows:
                if r['label_uid'] == uid:
                    r['label_id'] = r['label_id'] + '0'
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_TRUTH_CSV), change)
        with pytest.raises(ValueError, match='is not its city:label_id'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_two_test_rows_for_one_label(self, fake_extract):
        tagger_dir, _ = fake_extract
        uids = sorted({r['label_uid'] for r in _gz_rows_in(tagger_dir, cs.TAGGER_TRUTH_CSV)})
        first, second = uids[0], uids[1]

        def change(rows):
            for r in rows:
                if r['label_uid'] == second:
                    _relabel(r, *first.split(':'))
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_TRUTH_CSV), change)
        with pytest.raises(ValueError, match='is not unique'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_test_row_missing_from_cut_input(self, fake_extract):
        tagger_dir, _ = fake_extract
        uid = _first_test_uid(tagger_dir)
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_CUT_CSV),
                        lambda rows: rows.remove(next(r for r in rows if r['label_uid'] == uid)))
        with pytest.raises(ValueError, match='left rows unmatched'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_split_label_missing_from_cut_input(self, fake_extract):
        tagger_dir, _ = fake_extract
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_CUT_CSV),
                        lambda rows: rows.remove(next(r for r in rows if r['hf_split'] == 'train')))
        with pytest.raises(ValueError, match='left rows unmatched'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_test_row_in_another_city_in_cut_input(self, fake_extract):
        tagger_dir, _ = fake_extract
        uid = _first_test_uid(tagger_dir)

        def change(rows):
            row = next(r for r in rows if r['label_uid'] == uid)
            row['city'] = 'gamma'
        _rewrite_gz_csv(os.path.join(tagger_dir, cs.TAGGER_CUT_CSV), change)
        with pytest.raises(ValueError, match='pano or city differs'):
            cs.load_tagger(tagger_dir)

    def test_the_loader_refuses_a_test_row_with_no_pano(self, fake_extract):
        tagger_dir, _ = fake_extract
        uid = _first_test_uid(tagger_dir)
        for name in (cs.TAGGER_TRUTH_CSV, cs.TAGGER_CUT_CSV):
            def change(rows):
                for r in rows:
                    if r['label_uid'] == uid:
                        r['pano_id'] = ''
            _rewrite_gz_csv(os.path.join(tagger_dir, name), change)
        with pytest.raises(ValueError, match='has no pano_id'):
            cs.load_tagger(tagger_dir)

    def test_the_builder_refuses_a_cut_input_with_a_label_twice(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_SRC + 'cut_input.csv'
        lines = blobs[path].decode('utf-8').split('\n')
        blobs[path] = '\n'.join(lines[:2] + lines[1:]).encode('utf-8')
        with pytest.raises(ValueError, match='is not unique'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_a_prediction_its_labels_file_lacks(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_LABEL_FILES[2]  # fov50's
        lines = blobs[path].decode('utf-8').split('\n')
        blobs[path] = '\n'.join(lines[:1] + lines[2:]).encode('utf-8')
        _rescore(blobs, 'train_fov50_final', labels_sha256=hashlib.sha256(blobs[path]).hexdigest())
        with pytest.raises(ValueError, match='left rows unmatched'):
            _build_fake(monkeypatch, blobs)

    @pytest.mark.parametrize('how', ['extra', 'missing'])
    def test_the_builder_refuses_a_per_label_file_that_is_not_the_predictions_rows(self, monkeypatch, how):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_SRC + 'train_fov50_final_per_label.csv'
        lines = blobs[path].decode('utf-8').rstrip('\n').split('\n')
        lines = lines + ['extra.jpg,alpha,999,False'] if how == 'extra' else lines[:1] + lines[2:]
        blobs[path] = ('\n'.join(lines) + '\n').encode('utf-8')
        with pytest.raises(ValueError, match='right rows unmatched' if how == 'extra' else 'left rows unmatched'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_a_labels_row_whose_uid_is_not_its_city_and_label_id(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_LABEL_FILES[2]
        lines = blobs[path].decode('utf-8').split('\n')
        cells = lines[1].split(',')
        cells[3] = cells[3] + 'x'  # label_uid only
        lines[1] = ','.join(cells)
        blobs[path] = '\n'.join(lines).encode('utf-8')
        _rescore(blobs, 'train_fov50_final', labels_sha256=hashlib.sha256(blobs[path]).hexdigest())
        with pytest.raises(ValueError, match='fov50: .* names two labels'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_arms_that_share_a_labels_file_and_disagree_on_its_rows(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        # fov25 and fov25_s87 share labels_fov25; only the s87 arm's per-label file changes
        path = cs.TAGGER_SRC + 'train_fov25_s87_final_per_label.csv'
        lines = blobs[path].decode('utf-8').split('\n')
        cells = lines[1].split(',')
        cells[3] = 'True' if cells[3] == 'False' else 'False'
        lines[1] = ','.join(cells)
        blobs[path] = '\n'.join(lines).encode('utf-8')
        with pytest.raises(ValueError, match='fov25_s87: arms sharing .* disagree on its test rows'):
            _build_fake(monkeypatch, blobs)

    def test_the_builder_refuses_per_label_files_that_disagree_on_pano_in_train(self, monkeypatch):
        blobs, _ = _fake_rampnet()
        path = cs.TAGGER_SRC + 'train_fov50_final_per_label.csv'
        lines = blobs[path].decode('utf-8').split('\n')
        cells = lines[1].split(',')
        cells[3] = 'True' if cells[3] == 'False' else 'False'
        lines[1] = ','.join(cells)
        blobs[path] = '\n'.join(lines).encode('utf-8')
        with pytest.raises(ValueError, match='disagree on the truth'):
            _build_fake(monkeypatch, blobs)


def _gz_rows_in(tagger_dir, name):
    with gzip.open(os.path.join(tagger_dir, name), 'rt', encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


@pytest.fixture(scope='module')
def wide():
    """Eight arms on 180 rows, 3 a pano; the stratum is the first 120 rows (40 panos), leak-free is every row of
    an even-numbered pano, so the stratum's leak-free rows (60, on 20 panos) differ from both the stratum and the
    leak-free set (90) in rows and in panos, and keep 10 positives a tag."""
    data = _synthetic_tagger(n_panos=60, per_pano=3, arms=tuple(cs.TAGGER_ARMS))
    n = len(data['uids'])
    data['leak_free'] = np.arange(n) // 3 % 2 == 0
    mask = np.arange(n) < 120
    W = cs.pano_bootstrap_weights([{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])],
                                  20, 3)
    return data, mask, W, cs.tagger_stratum(data, mask, W, (37.5, 70.0))


def test_the_builder_keeps_labels_whose_ids_recur_across_cities(monkeypatch):
    """Review 2 (L1): built in the test body, not a fixture, so a builder that keys a label by `label_id` alone
    fails here rather than erroring in setup."""
    blobs, known = _fake_rampnet()
    files = _build_fake(monkeypatch, blobs)
    truth = list(csv.DictReader(io.StringIO(gzip.decompress(files[cs.TAGGER_TRUTH_CSV]).decode('utf-8'))))
    uids = {r['label_uid'] for r in truth}
    assert uids == set(known['depression'])
    assert len({u.split(':')[1] for u in uids}) < len(uids)
    assert len(truth) == len(cs.TAGGER_LABEL_FILES) * len(uids)


class TestTheTaggerWiringOnSyntheticInputs:
    """What `tagger_stratum` and `tagger_block` put in each block, checked against the data they were handed."""

    def test_the_stratum_counts_its_own_rows(self, wide):
        data, mask, _, cell = wide
        assert cell['n'] == 120 and cell['n_panos'] == len({data['pano_id'][i] for i in np.flatnonzero(mask)}) == 40
        assert cell['positives'] == {t: int(data['Y'][mask, j].sum()) for j, t in enumerate(data['tags'])}
        assert cell['window_deg'] == [37.5, 70.0]
        assert cs.tagger_stratum(data, mask, wide[2], (70.0, math.inf))['window_deg'] == [70.0, None]

    def test_each_tags_ap_is_its_own(self, wide):
        data, mask, _, cell = wide
        for arm in ('fov25', 'fov90'):
            probs = cs.float32_sigmoid(data['arms'][arm]['logits'])
            for t in cell['included']:
                j = data['tags'].index(t)
                assert cell['arms'][arm]['ap'][t] == pytest.approx(
                    cs.tie_grouped_ap(data['Y'][mask, j], probs[mask, j]), abs=1e-12), (arm, t)

    def test_a_scored_leak_free_cell_uses_the_strata_leak_free_rows(self, wide):
        data, mask, _, cell = wide
        lf = cell['leak_free']
        rows = mask & data['leak_free']
        assert lf['scored'] and lf['n'] == int(rows.sum()) == 60
        assert lf['n'] not in (int(mask.sum()), int(data['leak_free'].sum()))
        assert lf['n_panos'] == len({data['pano_id'][i] for i in np.flatnonzero(rows)}) == 20
        for arm in cs.TAGGER_ARMS:
            assert lf['arms'][arm]['mAP']['point'] == pytest.approx(
                cs.tagger_map(data, arm, rows, cell['included']), abs=1e-12), arm

    def test_a_cell_keeps_only_the_arms_it_is_asked_for(self):
        data = _synthetic_tagger(arms=('a', 'b'))
        n = len(data['uids'])
        tags, _ = cs.included_tags(data['Y'], np.ones(n, bool), data['tags'])
        cell = cs.tagger_cell(data, np.ones(n, bool), np.ones((1, n), int), tags, contrasts=(), arms=('a',))
        assert list(cell['arms']) == ['a']

    def test_the_block_reports_its_own_data(self, fake_extract):
        tagger_dir, known = fake_extract
        blocks = cs.tagger_block(tagger_dir, n_boot=20)
        t = blocks['tagger']
        data = cs.load_tagger(tagger_dir)
        n = len(data['uids'])
        assert t['n_test'] == n == t['all']['n']
        assert t['n_panos'] == len(set(data['pano_id'])) < n
        assert t['n_leak_free'] == int(data['leak_free'].sum()) < n
        cities = {}
        for c in data['city']:
            cities[c] = cities.get(c, 0) + 1
        assert t['cities'] == cities
        assert t['reading'] == cs.tagger_reading(t['rules'])
        assert t['reading'] != cs.tagger_reading({'v2': t['rules']['v3']}), 'the fake must tell v2 from v3 here'
        assert blocks['tagger_census_test']['n'] == n
        assert blocks['tagger_census_all']['n'] == known['n_split'] > n
