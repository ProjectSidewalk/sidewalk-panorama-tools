"""reports/<pull-date>-field20-post-deploy.md, and the reducer and verdict functions behind it (#230, #178).

The verdict functions are the decision rules of the #230 plan's section 5, written and committed before the
data was pulled; the tests here pin each branch on synthetic inputs, so a verdict in the report is the rule's
output, not a reading of the numbers.
"""

import itertools
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO_ROOT, 'reports', 'scripts')
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
import field20_post_deploy as fpd  # noqa: E402


def steady(city, label, size, streak=9, ended=None, first='2026-11-23', kinds=('k',)):
    """A steady set as the reducer emits it (section 3 C): field 20 >= 1 on `streak` known-consecutive nights."""
    return {'city': city, 'label': label, 'size': size, 'streak': streak, 'first_night': first,
            'ended_night': ended, 'kinds': list(kinds)}


# --------------------------------------------------------------------------------------------- rule 11


class TestRule11Verdict:
    """Section 5, rule 11 (floor 3, window 7)."""

    def test_no_sets_keeps_both(self):
        v = fpd.rule11_verdict([])
        assert v['floor']['verdict'] == 'keep' and v['floor']['value'] == 3
        assert v['window']['verdict'] == 'keep' and v['window']['value'] == 7

    def test_a_photo_host_set_at_the_floor_keeps_and_names_the_net_count_follow_up(self):
        v = fpd.rule11_verdict([steady('seattle-wa', 'photo-host', 13)])
        assert v['floor']['verdict'] == 'keep'
        assert v['photo_host_sets_warn'] == ['seattle-wa']
        assert any('net of photo-host answers' in r for r in v['floor']['reasons'])

    def test_a_same_ids_set_without_jons_no_remedy_keeps(self):
        v = fpd.rule11_verdict([steady('x', 'same-ids-nightly', 6)], earlier_sizes=())
        assert v['floor']['verdict'] == 'keep'
        assert any('working' in r for r in v['floor']['reasons'])
        assert v['annotations_needed'] == ['x']

    def test_a_same_ids_set_annotated_no_remedy_raises_the_floor_to_its_size_plus_one(self):
        v = fpd.rule11_verdict([steady('x', 'same-ids-nightly', 6)], earlier_sizes=(1, 2, 7, 276),
                               annotations={'x': 'no remedy'})
        assert v['floor'] == {'verdict': 'change', 'value': 7, 'reasons': v['floor']['reasons']}

    @pytest.mark.parametrize('blocker', [3, 4, 5, 6])
    def test_an_earlier_set_in_the_hidden_range_blocks_the_raise(self, blocker):
        v = fpd.rule11_verdict([steady('x', 'same-ids-nightly', 6)], earlier_sizes=(blocker,),
                               annotations={'x': 'no remedy'})
        assert v['floor']['verdict'] == 'keep'

    @pytest.mark.parametrize('outside', [2, 7, 276])
    def test_an_earlier_set_outside_the_hidden_range_does_not_block(self, outside):
        v = fpd.rule11_verdict([steady('x', 'same-ids-nightly', 6)], earlier_sizes=(outside,),
                               annotations={'x': 'no remedy'})
        assert v['floor']['verdict'] == 'change'

    def test_a_set_below_the_floor_keeps_records_the_miss_and_flags_a_shared_kind(self):
        v = fpd.rule11_verdict([steady('a', 'varying', 1, kinds=('timeout',)),
                                steady('b', 'same-ids-nightly', 2, kinds=('timeout',)),
                                steady('c', 'varying', 1, kinds=('other',))], earlier_sizes=())
        assert v['floor']['verdict'] == 'keep'
        assert v['misses'] == ['a', 'b', 'c']
        assert v['shared_kind_flags'] == {'timeout': ['a', 'b']}

    @pytest.mark.parametrize('label', ['varying', 'mixed'])
    def test_any_other_set_at_the_floor_keeps(self, label):
        v = fpd.rule11_verdict([steady('x', label, 50)], earlier_sizes=(), annotations={'x': 'no remedy'})
        assert v['floor']['verdict'] == 'keep'

    @pytest.mark.parametrize('streak', [7, 8, 9])
    def test_a_streak_of_7_to_9_that_ended_on_its_own_lengthens_the_window(self, streak):
        v = fpd.rule11_verdict([steady('x', 'varying', 4, streak=streak, first='2026-11-23',
                                       ended=fpd.add_days('2026-11-23', streak))])
        assert v['window'] == {'verdict': 'change', 'value': streak + 1, 'reasons': v['window']['reasons']}

    @pytest.mark.parametrize('streak', [6, 10, 25])
    def test_a_streak_outside_7_to_9_keeps_the_window(self, streak):
        v = fpd.rule11_verdict([steady('x', 'varying', 4, streak=streak, ended=fpd.add_days('2026-11-23', streak))])
        assert v['window']['verdict'] == 'keep'

    def test_a_streak_that_did_not_end_keeps_the_window(self):
        """`ended_night` None: the streak ran into the window's end or into an unknown night, which proves nothing."""
        assert fpd.rule11_verdict([steady('x', 'varying', 4, streak=8)])['window']['verdict'] == 'keep'

    def test_a_streak_below_the_floor_keeps_the_window(self):
        v = fpd.rule11_verdict([steady('x', 'varying', 2, streak=8, ended='2026-12-01')])
        assert v['window']['verdict'] == 'keep'

    @pytest.mark.parametrize('change', ['2026-11-23', '2026-11-27', '2026-12-01'])
    def test_a_change_on_our_side_inside_the_streak_or_on_its_end_keeps_the_window(self, change):
        v = fpd.rule11_verdict([steady('x', 'varying', 4, streak=8, ended='2026-12-01')], our_changes=(change,))
        assert v['window']['verdict'] == 'keep'

    @pytest.mark.parametrize('change', ['2026-11-22', '2026-12-02'])
    def test_a_change_outside_the_streak_does_not_block(self, change):
        v = fpd.rule11_verdict([steady('x', 'varying', 4, streak=8, ended='2026-12-01')], our_changes=(change,))
        assert v['window']['verdict'] == 'change'

    def test_sets_that_point_different_ways_keep_and_say_so(self):
        """Section 5: the fleet verdict is keep unless a change branch holds against EVERY set."""
        sets = [steady('x', 'same-ids-nightly', 6), steady('seattle-wa', 'photo-host', 13),
                steady('y', 'varying', 8, streak=8, ended='2026-12-01')]
        v = fpd.rule11_verdict(sets, earlier_sizes=(), annotations={'x': 'no remedy'})
        assert v['floor']['verdict'] == 'keep' and v['window']['verdict'] == 'keep'
        assert any('split' in r for r in v['floor']['reasons'])
        assert any('split' in r for r in v['window']['reasons'])

    def test_two_sets_that_agree_change_together(self):
        sets = [steady('x', 'varying', 4, streak=8, ended='2026-12-01'),
                steady('y', 'varying', 5, streak=8, ended='2026-12-01')]
        assert fpd.rule11_verdict(sets)['window'] == {'verdict': 'change', 'value': 9,
                                                      'reasons': fpd.rule11_verdict(sets)['window']['reasons']}

    def test_two_no_remedy_sets_disagreeing_on_the_new_floor_keep(self):
        sets = [steady('x', 'same-ids-nightly', 6), steady('y', 'same-ids-nightly', 9)]
        v = fpd.rule11_verdict(sets, earlier_sizes=(), annotations={'x': 'no remedy', 'y': 'no remedy'})
        assert v['floor']['verdict'] == 'keep'

    def test_the_earlier_reports_sets_are_the_11_05_reports(self):
        """Section 5's 'what the committed data already settles': 1, 1, 1, 4, 10, 15, 16 and 276."""
        assert sorted(fpd.EARLIER_STEADY_SET_SIZES) == [1, 1, 1, 4, 10, 15, 16, 276]
        # Against these the floor can be raised only to 4 (a set of 3 annotated no remedy).
        v = fpd.rule11_verdict([steady('x', 'same-ids-nightly', 3)], annotations={'x': 'no remedy'})
        assert v['floor']['value'] == 4
        v = fpd.rule11_verdict([steady('x', 'same-ids-nightly', 4)], annotations={'x': 'no remedy'})
        assert v['floor']['verdict'] == 'keep', "taipei's 4 lies in [3, 5)"


# --------------------------------------------------------------------------------------------- count floor


def quiet(city, alarm_raised, label='same-ids-nightly'):
    return {'city': city, 'alarm_raised': alarm_raised, 'label': label}


def uncaught(city, smallest, nights=2, largest=None):
    return {'city': city, 'smallest': smallest, 'largest': smallest if largest is None else largest,
            'nights': nights}


class TestCountFloorVerdict:
    """Section 5, the count floor (10)."""

    def test_nothing_observed_keeps(self):
        v = fpd.count_floor_verdict([], [], earlier_quiet=())
        assert v['verdict'] == 'keep' and v['value'] == 10

    def test_a_same_ids_run_at_the_floor_keeps_and_names_the_set_aside_follow_up(self):
        v = fpd.count_floor_verdict([quiet('burnaby', 10)], [], earlier_quiet=())
        assert v['verdict'] == 'keep'
        assert v['set_aside_follow_up'] == ['burnaby']

    def test_a_same_ids_run_below_the_floor_names_no_follow_up(self):
        assert fpd.count_floor_verdict([quiet('b', 9)], [], earlier_quiet=())['set_aside_follow_up'] == []

    @pytest.mark.parametrize('smallest', [5, 6, 9])
    def test_an_uncaught_set_of_5_to_9_lowers_the_floor_when_twice_the_same_ids_max_allows(self, smallest):
        v = fpd.count_floor_verdict([quiet('p', 2)], [uncaught('x', smallest)], earlier_quiet=())
        assert v['verdict'] == 'change' and v['value'] == smallest

    def test_with_no_same_ids_run_the_lower_floor_is_unopposed(self):
        assert fpd.count_floor_verdict([], [uncaught('x', 5)], earlier_quiet=())['value'] == 5

    def test_twice_the_same_ids_max_is_inclusive(self):
        assert fpd.count_floor_verdict([quiet('p', 3)], [uncaught('x', 6)], earlier_quiet=())['verdict'] == 'change'
        assert fpd.count_floor_verdict([quiet('p', 4)], [uncaught('x', 7)], earlier_quiet=())['verdict'] == 'keep'

    def test_a_varying_quiet_run_does_not_count_toward_the_same_ids_max(self):
        v = fpd.count_floor_verdict([quiet('p', 8, label='varying')], [uncaught('x', 5)], earlier_quiet=())
        assert v['verdict'] == 'change'

    @pytest.mark.parametrize('smallest', [4, 10, 12])
    def test_an_uncaught_set_outside_5_to_9_keeps(self, smallest):
        assert fpd.count_floor_verdict([], [uncaught('x', smallest)], earlier_quiet=())['verdict'] == 'keep'

    def test_an_uncaught_set_on_one_night_keeps(self):
        assert fpd.count_floor_verdict([], [uncaught('x', 6, nights=1)], earlier_quiet=())['verdict'] == 'keep'

    def test_the_earlier_reports_same_ids_runs_make_lowering_unreachable(self):
        """Section 5: burnaby's 10, bayonne-fr's 15 (11-05) and st-louis-mo's 16 (10-06) - twice 16 is 32."""
        assert max(q['alarm_raised'] for q in fpd.EARLIER_QUIET_RUNS) == 16
        v = fpd.count_floor_verdict([], [uncaught('x', 9)])
        assert v['verdict'] == 'keep'
        assert any('twice' in r for r in v['reasons'])

    def test_two_uncaught_sets_that_disagree_keep(self):
        v = fpd.count_floor_verdict([], [uncaught('x', 5), uncaught('y', 7)], earlier_quiet=())
        assert v['verdict'] == 'keep' and any('split' in r for r in v['reasons'])

    def test_an_uncaught_set_beside_one_outside_the_range_keeps(self):
        v = fpd.count_floor_verdict([], [uncaught('x', 5), uncaught('y', 12)], earlier_quiet=())
        assert v['verdict'] == 'keep'


# --------------------------------------------------------------------------------------------- gate


class TestGateVerdict:
    """Section 5, the mean-raise gate (60 s)."""

    def test_below_the_evidence_bar_the_gate_is_left(self):
        v = fpd.gate_verdict(L=20.0, U=212.0, distinct_alarm_raisers=9, quiet_runs=4)
        assert v['verdict'] == 'left' and v['value'] == 60.0
        assert 'not observed' in v['reasons'][0]

    @pytest.mark.parametrize('raisers, runs', [(10, 0), (0, 5), (10, 5)])
    def test_either_half_of_the_bar_is_enough(self, raisers, runs):
        assert fpd.gate_verdict(L=20.0, U=212.0, distinct_alarm_raisers=raisers, quiet_runs=runs)['verdict'] == 'keep'

    def test_between_l_and_u_keeps_and_records_both_margins(self):
        v = fpd.gate_verdict(L=20.0, U=212.0, distinct_alarm_raisers=10, quiet_runs=0)
        assert v['verdict'] == 'keep'
        assert v['margins'] == {'above_L': 40.0, 'below_U': 152.0}

    def test_l_at_the_gate_with_a_gap_moves_it_to_the_rounded_geometric_mean(self):
        # sqrt(60 * 600) = 189.7 -> 190; 1.5 * 60 = 90 <= 190 <= 600 / 1.5 = 400.
        v = fpd.gate_verdict(L=60.0, U=600.0, distinct_alarm_raisers=10, quiet_runs=0)
        assert v['verdict'] == 'change' and v['value'] == 190.0

    def test_l_above_the_gate_without_a_gap_is_no_gap(self):
        # sqrt(100 * 212) = 145.6 -> 150; 1.5 * 100 = 150 <= 150, but 150 > 212 / 1.5 = 141.3.
        v = fpd.gate_verdict(L=100.0, U=212.0, distinct_alarm_raisers=10, quiet_runs=0)
        assert v['verdict'] == 'no-gap' and v['value'] == 60.0

    def test_the_gap_bounds_are_inclusive(self):
        # sqrt(40 * 360) = 120 exactly: 1.5 * 80 = 120 needs L = 80; use L = 80, U = 270: sqrt = 146.97 -> 150.
        # 1.5 * 80 = 120 <= 150 <= 270 / 1.5 = 180: change.
        assert fpd.gate_verdict(L=80.0, U=270.0, distinct_alarm_raisers=10, quiet_runs=0)['value'] == 150.0
        # L = 100, U = 225: sqrt = 150 -> 150; 1.5 * 100 = 150 <= 150 <= 225 / 1.5 = 150: change, both edges.
        assert fpd.gate_verdict(L=100.0, U=225.0, distinct_alarm_raisers=10, quiet_runs=0)['verdict'] == 'change'

    def test_l_above_u_is_no_gap(self):
        assert fpd.gate_verdict(L=300.0, U=212.0, distinct_alarm_raisers=10, quiet_runs=5)['verdict'] == 'no-gap'

    def test_u_at_or_below_the_gate_is_outside_the_rules(self):
        """The plan has no branch for a blackhole cheaper than the gate: reported, never guessed."""
        v = fpd.gate_verdict(L=20.0, U=60.0, distinct_alarm_raisers=10, quiet_runs=5)
        assert v['verdict'] == 'unsettled'

    def test_an_unknown_l_or_u_above_the_bar_is_unsettled(self):
        assert fpd.gate_verdict(L=None, U=212.0, distinct_alarm_raisers=10, quiet_runs=5)['verdict'] == 'unsettled'
        assert fpd.gate_verdict(L=20.0, U=None, distinct_alarm_raisers=10, quiet_runs=5)['verdict'] == 'unsettled'

    def test_round_to_ten_seconds(self):
        assert fpd.round_to_10(144.9) == 140.0 and fpd.round_to_10(145.0) == 150.0 and fpd.round_to_10(5.0) == 10.0


# --------------------------------------------------------------------------------------------- closing #178


class TestClosing178:
    """Section 8 and decision 5 (provisional)."""

    @pytest.mark.parametrize('count, gate, closes', [
        ('keep', 'keep', True), ('change', 'keep', True), ('keep', 'change', True), ('change', 'change', True),
        ('keep', 'left', True),         # decision 5, provisional
        ('keep', 'no-gap', False), ('change', 'no-gap', False),
        ('keep', 'unsettled', False),
    ])
    def test_the_table(self, count, gate, closes):
        assert fpd.closes_178(count, gate)['closes'] is closes


# --------------------------------------------------------------------------------------------- totality


class TestEveryInputYieldsAVerdict:

    def test_rule11(self):
        labels = ('photo-host', 'same-ids-nightly', 'varying', 'mixed')
        for label, size, streak, ended, note in itertools.product(
                labels, (0, 1, 2, 3, 4, 5, 276), (6, 7, 8, 9, 10), (None, 'end'), (None, 'no remedy', 'has a remedy')):
            s = steady('x', label, size, streak=streak, ended=fpd.add_days('2026-11-23', streak) if ended else None)
            v = fpd.rule11_verdict([s], annotations={'x': note} if note else None)
            assert v['floor']['verdict'] in ('keep', 'change') and v['window']['verdict'] in ('keep', 'change')
            assert isinstance(v['floor']['value'], int) and isinstance(v['window']['value'], int)
            assert v['floor']['reasons'] and v['window']['reasons']

    def test_count_floor(self):
        for qs, smallest, nights in itertools.product((0, 3, 9, 10, 16), (0, 4, 5, 9, 10), (1, 2, 5)):
            v = fpd.count_floor_verdict([quiet('q', qs)] if qs else [], [uncaught('u', smallest, nights=nights)])
            assert v['verdict'] in ('keep', 'change') and v['reasons']

    def test_gate(self):
        values = (None, 0.0, 20.0, 59.9, 60.0, 60.1, 100.0, 212.0, 600.0)
        for L, U, raisers, runs in itertools.product(values, values, (0, 9, 10), (0, 4, 5)):
            v = fpd.gate_verdict(L=L, U=U, distinct_alarm_raisers=raisers, quiet_runs=runs)
            assert v['verdict'] in fpd.GATE_VERDICTS and v['reasons']
            assert fpd.closes_178('keep', v['verdict'])['closes'] in (True, False)


# --------------------------------------------------------------------------------------------- pins


class TestTheConstantsArePinned:
    """Section 4, test 5: the script's copies are production's, and the earlier reports' figures are theirs."""

    def test_the_rule_11_constants_are_the_analyzers(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('log_analyzer_analyze_230',
                                                      os.path.join(REPO_ROOT, 'log_analyzer', 'analyze.py'))
        analyze = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(analyze)
        assert (fpd.RULE_MIN_RAISED, fpd.RULE_NIGHTS) == (analyze.STEADY_RAISE_MIN_RAISED, analyze.STEADY_RAISE_NIGHTS)

    def test_the_images_no_success_constants_are_the_runners(self):
        import DownloadRunner
        assert fpd.COUNT_FLOOR == DownloadRunner.IMAGE_NO_SUCCESS_MIN_RAISED
        assert fpd.GATE_SECONDS == DownloadRunner.IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS

    def test_the_earlier_steady_sets_are_the_11_05_reports(self):
        import json
        with open(os.path.join(REPO_ROOT, 'reports', 'data', '2026-11-05-field20-fleet-raisers.json'),
                  encoding='utf-8') as f:
            earlier = json.load(f)
        assert sorted(fpd.EARLIER_STEADY_SET_SIZES) == sorted(earlier['cities'][c]['max'] for c in earlier['raisers'])

    def test_the_earlier_quiet_runs_of_10_06_are_its_jsons(self):
        import json
        with open(os.path.join(REPO_ROOT, 'reports', 'data', '2026-10-06-fleet-thresholds.json'),
                  encoding='utf-8') as f:
            runs = json.load(f)['runs']
        quiet = sorted((r['city'], r['raised']) for r in runs if r['answered'] == 0 and r['raised'] >= 1)
        assert sorted({(q['city'], q['alarm_raised']) for q in fpd.EARLIER_QUIET_RUNS
                       if q['report'] == '2026-10-06'}) == sorted(set(quiet))


class TestMutationSurvivorsFromTheFirstPass:
    """Three mutants survived the first battery over the verdict functions; each gets the case it lacked."""

    def test_a_set_in_this_window_blocks_a_raise_like_an_earlier_one(self):
        """Literal section 5: 'no other set, here or in the 11-05 report' - here includes a second no-remedy set."""
        sets = [steady('x', 'same-ids-nightly', 6), steady('y', 'same-ids-nightly', 6)]
        v = fpd.rule11_verdict(sets, earlier_sizes=(), annotations={'x': 'no remedy', 'y': 'no remedy'})
        assert v['floor']['verdict'] == 'keep'

    def test_the_lower_bound_of_the_gap_binds_after_rounding(self):
        # sqrt(101 * 225.5) = 150.9 -> 150; 150 <= 225.5 / 1.5 = 150.3, but 150 < 1.5 * 101 = 151.5.
        assert fpd.gate_verdict(L=101.0, U=225.5, distinct_alarm_raisers=10, quiet_runs=0)['verdict'] == 'no-gap'

    def test_an_unsettled_gate_says_so_when_178_stays_open(self):
        assert 'unsettled' in fpd.closes_178('keep', 'unsettled')['reason']
