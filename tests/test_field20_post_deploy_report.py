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


# --------------------------------------------------------------------------------------------- the reducer

import field20_raisers as f20  # noqa: E402
import fleet_thresholds as ft  # noqa: E402


def row(ts, raised, success=0, width=20):
    """A packed log.csv row as read_log_csv returns it: field 20 = `raised` ('' blank), field 7 = success."""
    fields = [ts] + ['0'] * 18 + [str(raised)]
    fields[6] = str(success)
    return {'ts': ts, 'fields': fields[:width] + [''] * (19 - width)}


def at(day, hour=19, month=11, offset='-08:00'):
    return '2026-%02d-%02d %02d:00:00.000000%s' % (month, day, hour, offset)


class TestTheClocks:
    """Section 2: night = the stamp's own clock minus 12 h; era and host go by the instant."""

    def test_a_row_stamped_on_the_morning_of_11_24_is_night_11_23_but_new_code_on_the_new_host(self):
        """Hypothetical: the real cutover rows are stamped in the 14:00 hour, night 11-24 (review 1, nit 1)."""
        ts = '2026-11-24 11:30:00-08:00'
        assert f20.night_of(ts) == '2026-11-23'
        assert f20.utc_date_of(ts) == '2026-11-24', 'the analyzer puts it on another date'
        assert fpd.era_of(ts) == 'deee721' and fpd.host_of(ts) == 'new'

    def test_the_old_hosts_last_night_and_the_era_boundaries(self):
        assert (fpd.era_of(at(23)), fpd.host_of(at(23))) == ('8477b32', 'old')
        assert fpd.era_of(at(15)) == 'to-11-15' and fpd.host_of(at(15)) == 'old'
        assert fpd.era_of('2026-11-16 02:00:00-08:00') == 'to-11-15', "night 11-15's after-midnight pass"
        assert fpd.era_of(at(18)) == '8477b32'
        assert fpd.era_of(at(1, month=12)) == 'deee721'
        assert fpd.era_of(at(7, month=12)) == 'unrecorded' and fpd.host_of(at(7, month=12)) == 'new'

    def test_an_era_starts_at_its_own_instant(self):
        """Mutation survivor: `>` for `>=` moved a row stamped at an era's start into the era before."""
        for label, start in fpd.ERAS[1:]:
            assert fpd.era_of(start) == label, label
        assert fpd.host_of(fpd.NEW_HOST_FROM) == 'new'

    def test_night_11_04s_after_midnight_row_is_before_the_first_night(self):
        assert f20.night_of('2026-11-05 01:30:00-08:00') == '2026-11-04' < fpd.FIRST_NIGHT


class TestCityNights:

    def test_a_nights_value_is_the_max_of_its_passes(self):
        nights = fpd.city_nights([row(at(18), 200), row(at(18, 23), 3), row(at(19), ''), row(at(19, 21), 7)])
        assert nights['2026-11-18']['raised'] == 200 and nights['2026-11-19']['raised'] == 7

    def test_the_three_kinds_of_unknown_night(self):
        rows = [row(at(18), 1), row(at(20), ''), row(at(21), 5, width=19)]
        nights = fpd.city_nights(rows)
        days = f20.calendar('2026-11-18', '2026-11-21')
        assert fpd.unknown_nights(nights, days) == {'no run': ['2026-11-19'], 'blank field 20': ['2026-11-20'],
                                                     '19-field row': ['2026-11-21']}

    def test_a_19_field_row_beside_a_blank_20_field_row_is_blank(self):
        nights = fpd.city_nights([row(at(18), 4, width=19), row(at(18, 22), '')])
        assert nights['2026-11-18']['raised'] is None and nights['2026-11-18']['unknown'] == 'blank field 20'

    def test_a_night_is_partial_only_when_every_pass_stopped_on_max_runtime(self):
        rows = [row(at(18), 9), row(at(18, 23), 9), row(at(19), 9)]
        nights = fpd.city_nights(rows, stops={0: 'max-runtime', 1: 'max-runtime', 2: 'max-runtime'})
        assert nights['2026-11-18']['partial'] and nights['2026-11-19']['partial']
        nights = fpd.city_nights(rows, stops={0: 'max-runtime', 1: None})
        assert not nights['2026-11-18']['partial']
        assert not nights['2026-11-19']['partial'], 'an unpaired pass is not known to be partial'
        assert nights['2026-11-19']['partial_unknown']

    def test_a_paired_max_runtime_pass_beside_an_unpaired_one_is_not_partial(self):
        """Mutation survivor: dropping the `unpaired == 0` term called this night partial."""
        nights = fpd.city_nights([row(at(18), 9), row(at(18, 23), 9)], stops={0: 'max-runtime'})
        assert not nights['2026-11-18']['partial'] and nights['2026-11-18']['partial_unknown']

    def test_downloads_are_fields_7_and_8_summed(self):
        nights = fpd.city_nights([row(at(18), 5, success=7), row(at(18, 22), 5, success=2)])
        assert nights['2026-11-18']['downloaded'] == 9

    def test_streaks_count_known_consecutive_nights_and_an_unknown_one_breaks_them(self):
        values = {'2026-11-18': 3, '2026-11-19': 4, '2026-11-20': None, '2026-11-21': 3, '2026-11-22': 3,
                  '2026-11-23': 0}
        nights = {d: {'raised': v} for d, v in values.items()}
        days = f20.calendar('2026-11-18', '2026-11-24')
        assert fpd.streaks(nights, days, 1) == [('2026-11-18', '2026-11-19', 2, None),
                                                 ('2026-11-21', '2026-11-22', 2, '2026-11-23')]
        assert fpd.streaks(nights, days, 4) == [('2026-11-19', '2026-11-19', 1, None)]


def attrib(ids=(), ph=0, partial=False, attributed=True):
    """One night's attribution: the non-photo-host raise ids of its passes, and its photo-host answers."""
    return {'ids': set(ids), 'photo_host': ph, 'other': len(ids), 'partial': partial, 'attributed': attributed}


class TestSteadySets:

    DAYS = f20.calendar('2026-11-18', '2026-11-27')

    def nights(self, values):
        return {d: {'raised': v, 'partial': False} for d, v in zip(self.DAYS, values)}

    def test_a_set_needs_seven_known_consecutive_nights_at_one_or_more(self):
        assert fpd.steady_sets(self.nights([1] * 6 + [0] * 4), self.DAYS, {}) == []
        sets = fpd.steady_sets(self.nights([1] * 7 + [0] * 3), self.DAYS, {})
        assert [(s['first_night'], s['streak'], s['ended_night']) for s in sets] == [('2026-11-18', 7, '2026-11-25')]

    def test_a_streak_into_the_windows_end_has_not_ended(self):
        (s,) = fpd.steady_sets(self.nights([2] * 10), self.DAYS, {})
        assert s['ended_night'] is None and s['streak'] == 10

    def test_photo_host_when_every_raise_is_a_photo_host_answer(self):
        attr = {d: attrib(ph=13) for d in self.DAYS}
        (s,) = fpd.steady_sets(self.nights([13] * 10), self.DAYS, attr)
        assert s['label'] == 'photo-host' and s['size'] == 13

    def test_same_ids_nightly_across_a_partial_night_that_saw_a_subset(self):
        nights = self.nights([3] * 4 + [1] + [3] * 5)
        nights[self.DAYS[4]]['partial'] = True
        attr = {d: attrib(ids={'a', 'b', 'c'}) for d in self.DAYS}
        attr[self.DAYS[4]] = attrib(ids={'a'}, partial=True)
        (s,) = fpd.steady_sets(nights, self.DAYS, attr)
        assert s['label'] == 'same-ids-nightly'
        assert s['size'] == 3, 'the size is the smallest NON-partial night'
        assert s['partial_nights'] == 1

    def test_varying_when_ids_change_between_non_partial_nights(self):
        attr = {d: attrib(ids={'a', d}) for d in self.DAYS}
        (s,) = fpd.steady_sets(self.nights([2] * 10), self.DAYS, attr)
        assert s['label'] == 'varying'

    def test_mixed_when_photo_host_and_other_raises_share_the_set(self):
        attr = {d: attrib(ids={'a'}, ph=1) for d in self.DAYS}
        (s,) = fpd.steady_sets(self.nights([2] * 10), self.DAYS, attr)
        assert s['label'] == 'mixed'

    def test_unattributed_when_no_night_of_it_paired(self):
        (s,) = fpd.steady_sets(self.nights([2] * 10), self.DAYS, {})
        assert s['label'] == 'unattributed' and s['nights_attributed'] == 0


# The photo-host classifier against production: every `raise Photosphere*Error` site in gsv.py, by its source.

GSV_SOURCE = os.path.join(REPO_ROOT, 'downloaders', 'gsv.py')


def photosphere_raise_sites():
    """(exception class name, format string) for every `raise Photosphere*Error('...' % ...)` in gsv.py."""
    import ast
    with open(GSV_SOURCE, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    sites = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                and getattr(node.exc.func, 'id', '').startswith('Photosphere')):
            arg = node.exc.args[0]
            assert isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Mod), ast.dump(arg)
            sites.append((node.exc.func.id, arg.left.value))
    return sites


def fill(template, status=404):
    """A format string filled the way its raise fills it: the first %s of a host error is the status."""
    import re as _re
    out, first = [], True
    for piece in _re.split(r'(%[sdr])', template):
        if piece in ('%s', '%d', '%r'):
            out.append(str(status) if first else 'CAoSx')
            first = False
        else:
            out.append(piece)
    return ''.join(out)


def raise_line_for(message):
    return ('ERROR:root:IMAGEDOWNLOAD: Failed to download pano CAoSx due to error %s (after 0.4 s)' % message)


class TestThePhotoHostClassifier:

    def test_there_are_the_five_sites_the_plan_names(self):
        names = [n for n, _ in photosphere_raise_sites()]
        assert names.count('PhotosphereHostError') == 1 and names.count('PhotosphereBodyError') == 4

    @pytest.mark.parametrize('status', [400, 403, 404, 410, 500, 502, 503])
    def test_every_site_agrees_with_gsvs_own_predicate(self, status):
        from downloaders import gsv
        for name, template in photosphere_raise_sites():
            message = fill(template, status)
            error = (gsv.PhotosphereHostError(message, status) if name == 'PhotosphereHostError'
                     else gsv.PhotosphereBodyError(message))
            assert fpd.is_photo_host_line(raise_line_for(message)) is gsv.is_photo_host_answer(error), message

    def test_a_landing_on_the_interstitial_is_not_an_answer(self):
        line = raise_line_for('photo host landed on https://www.google.com/sorry/index for photosphere CAoSx: u')
        assert fpd.is_photo_host_line(line) is False

    def test_the_925fee6_era_texts(self):
        """#227 as merged: no `(F form)` in the host error, and the older complete-JPEG wording."""
        assert fpd.is_photo_host_line(raise_line_for('photo host answered 404, not 200, for photosphere CAoSx: u'))
        assert not fpd.is_photo_host_line(raise_line_for('photo host answered 503, not 200, for photosphere CAoSx: u'))
        assert fpd.is_photo_host_line(raise_line_for(
            'pano CAoSx: the photo host answered 200 with 1234 bytes that are not a complete JPEG: u'))

    def test_a_cbk_raise_and_a_timeout_are_not_answers(self):
        assert not fpd.is_photo_host_line(raise_line_for('cbk probe answered 400, not 200: u'))
        assert not fpd.is_photo_host_line(raise_line_for(
            "HTTPSConnectionPool(host='lh3.ggpht.com', port=443): Max retries exceeded with url: /p/x (Caused by "
            "ConnectTimeoutError(<x>, 'Connection to lh3.ggpht.com timed out. (connect timeout=30)'))"))


class TestKindFolding:

    def test_two_panos_with_the_same_error_are_one_kind(self):
        a = raise_line_for('photo host answered 404, not 200, for photosphere CAoSaaa (CIHM form): '
                           'https://lh3.ggpht.com/p/CIHM0og1=s0').replace('CAoSx', 'CAoSaaa')
        b = raise_line_for('photo host answered 404, not 200, for photosphere CAoSbbb (CIHM form): '
                           'https://lh3.ggpht.com/p/CIHM0og2=s0').replace('CAoSx', 'CAoSbbb')
        assert fpd.fold_kind(a, 'CAoSaaa') == fpd.fold_kind(b, 'CAoSbbb')
        assert 'CAoS' not in fpd.fold_kind(a, 'CAoSaaa') and 'http' not in fpd.fold_kind(a, 'CAoSaaa')

    def test_a_panoramax_picture_id_folds_too(self):
        u = '0a1b2c3d-0000-4000-8000-00000000abcd'
        line = raise_line_for('Panoramax hd asset for picture %s redirected (302)' % u).replace('CAoSx', u)
        assert '<uuid>' in fpd.fold_kind(line, u) or '<pano>' in fpd.fold_kind(line, u)

    def test_different_errors_stay_different_kinds(self):
        assert fpd.fold_kind(raise_line_for('photo host answered 404, not 200, for photosphere CAoSx: u'), 'CAoSx') \
            != fpd.fold_kind(raise_line_for('cbk probe answered 400, not 200: u'), 'CAoSx')


class TestPercentiles:

    def test_undefined_below_the_sample_sizes(self):
        p = fpd.seconds_summary([1.0] * 9)
        assert p['n'] == 9 and p['median'] == 1.0 and p['p90'] is None and p['p99'] is None and p['max'] == 1.0
        p = fpd.seconds_summary([float(i) for i in range(10)])
        assert p['p90'] is not None and p['p99'] is None
        assert fpd.seconds_summary([float(i) for i in range(100)])['p99'] is not None

    def test_empty_is_all_undefined_but_n(self):
        assert fpd.seconds_summary([]) == {'n': 0, 'median': None, 'p90': None, 'p99': None, 'max': None}


class TestTheUtcFireDatesAndTheRunnersMean:
    """Mutation survivors of the reducer pass: per-date max, and the mean only when every alarm raise has seconds."""

    def test_a_utc_dates_value_is_the_max_of_its_rows(self):
        rows = [row('2026-11-%02d 19:00:00-08:00' % d, 3) for d in range(18, 25)]
        assert fpd._utc_fire_dates(rows) == ['2026-11-25']
        rows.append(row('2026-11-24 20:00:00-08:00', 1))   # the same UTC date (11-25), a later, smaller pass
        assert fpd._utc_fire_dates(rows) == ['2026-11-25']

    def test_the_runners_mean_is_undefined_when_an_alarm_raise_has_no_seconds(self):
        lines = ['ERROR:root:IMAGEDOWNLOAD: Failed to download pano A due to error boom (after 90.0 s)',
                 'ERROR:root:IMAGEDOWNLOAD: Failed to download pano B due to error bang']
        run = {'raise_ids': ['A', 'B'], 'raise_lines': lines, 'raise_seconds': [90.0, None],
               'no_success_line': None}
        rec = {'answered': 0, 'success': 0, 'fallback': 0, 'stop': 'max-runtime'}
        out, _ = fpd._run_record('x', run, rec, row(at(18), 2))
        assert out['runner_mean_seconds'] is None and out['alarm_raises_without_seconds'] == 1
        run['raise_seconds'] = [90.0, 30.0]
        out, _ = fpd._run_record('x', run, rec, row(at(18), 2))
        assert out['runner_mean_seconds'] == 60.0


class TestTheBlackholeAndTheRunnerLine:

    def test_u_is_the_smallest_failed_duration_on_the_named_nights(self):
        lines = ['2026-11-21 19:03:32,139 ERROR la-piedad: failed (exit 1) in 3.5 min',
                 '2026-11-21 19:07:03,079 ERROR madison-wi: failed (exit 1) in 3.4 min',
                 '2026-11-22 03:07:03,079 ERROR late: failed (exit 1) in 3.3 min',      # night 11-21
                 '2026-11-20 19:07:03,079 ERROR other-night: failed (exit 1) in 0.1 min',
                 '2026-11-21 19:10:00,000 INFO fine: ok (exit 0) in 0.2 min']
        u = fpd.blackhole(lines, nights=('2026-11-21', '2026-11-22'))
        assert u['U_seconds'] == pytest.approx(198.0) and u['cities'] == 3
        assert u['mean_seconds'] == pytest.approx((3.5 + 3.4 + 3.3) / 3 * 60)

    def test_an_outage_raise_is_a_max_retries_with_a_connect_or_read_timeout(self):
        assert fpd.is_outage_line(raise_line_for('Max retries exceeded with url: /x (Caused by '
                                                 'ConnectTimeoutError(...))'))
        assert fpd.is_outage_line(raise_line_for('Max retries exceeded with url: /x (Caused by ReadTimeoutError(..))'))
        assert not fpd.is_outage_line(raise_line_for('Max retries exceeded with url: /x (Caused by '
                                                     'ResponseError(too many 500 error responses))'))
        assert not fpd.is_outage_line(raise_line_for('ConnectTimeoutError without the retries'))

    @pytest.mark.parametrize('line, raised, ph, ok', [
        ('all 3 attempted panos raised and none was answered; nothing', 3, 0, True),
        ('all 3 attempted panos raised and none was answered (2 photo-host answer(s) set aside); x', 5, 2, True),
        ('all 5 attempted panos raised and none was answered (2 photo-host answer(s) set aside); x', 5, 2, False),
        ('all 3 attempted panos raised and none was answered (2 photo-host answer(s) set aside); x', 5, 1, False),
        # Before b038dea the line set nothing aside and said all the raises, photo-host answers included.
        ('all 5 attempted panos raised and none was answered; nothing', 5, 1, True),
        ('all 4 attempted panos raised and none was answered; nothing', 5, 1, False),
    ])
    def test_the_runner_line_counts_raises_net_of_the_set_aside(self, line, raised, ph, ok):
        run = ft.split_image_runs(['ERROR:root:IMAGEDOWNLOAD: WARNING - ' + line,
                                   'DEBUG:root:IMAGEDOWNLOAD: Final result: Completed 1 of 1 (0 success, 0 fallback '
                                   'success, 1 failed, 0 skipped)'])[0]
        assert fpd.runner_line_agrees(run, raised, ph) is ok


# --------------------------------------------------------------------------------------------- the committed data

import gzip  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402

DATA = os.path.join(REPO_ROOT, 'reports', 'data')
REPORT = os.path.join(REPO_ROOT, 'reports', '2026-12-08-field20-post-deploy.md')

_spec = importlib.util.spec_from_file_location('log_analyzer_analyze_230b',
                                               os.path.join(REPO_ROOT, 'log_analyzer', 'analyze.py'))
analyze_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(analyze_mod)


@pytest.fixture(scope='module')
def result():
    return fpd.analyze(DATA)


class TestTheCommittedArtifact:

    def test_the_json_is_what_the_extracts_reduce_to(self, result):
        with open(os.path.join(DATA, fpd.RESULT_FILE), encoding='utf-8') as f:
            committed = json.load(f)
        assert json.loads(json.dumps(result)) == committed

    @pytest.mark.parametrize('role', ['log_csv', 'scrape_log', 'queue_log'])
    def test_no_extract_carries_a_token(self, role):
        """richmond-va's scrape.log on the store still holds a Mapillary token (#100); the packer redacts it."""
        with gzip.open(os.path.join(DATA, fpd.FILES[role]), 'rt', encoding='utf-8') as f:
            text = f.read()
        assert ft.redact(text) == text
        assert 'MLY|' not in text.replace('MLY|<redacted>', '')

    def test_both_run_checks_hold_on_every_run_they_apply_to(self, result):
        c = result['checks']
        assert c['field20_runs_checked'] > 0 and c['field20_equal_raise_lines'] == c['field20_runs_checked']
        assert c['runner_lines'] > 0, 'guards the guard: five runs carry the line in the context nights'
        assert c['runner_lines_agree'] == c['runner_lines']
        assert result['alignment_summary']['paired'] == result['alignment_summary']['image_rows']

    def test_the_real_analyzer_fires_on_exactly_the_utc_dates_the_script_says(self, result, tmp_path):
        """rule 11 (analyze.steady_raisers) on each city's committed rows, cut at every UTC date that has a row."""
        rows = {}
        with gzip.open(os.path.join(DATA, fpd.FILES['log_csv']), 'rt', encoding='utf-8') as f:
            for line in f:
                city, rest = line.rstrip('\n').split(',', 1)
                if f20.night_of(rest.split(',', 1)[0]) >= fpd.FIRST_NIGHT:
                    rows.setdefault(city, []).append(rest)
        fired = 0
        for city, city_rows in sorted(rows.items()):
            path = tmp_path / ('%s.csv' % city)
            path.write_text('\n'.join(city_rows) + '\n', encoding='utf-8')
            df = analyze_mod.read_log(path)
            df['date'] = df['start_time'].dt.normalize()
            expected = set(result['rule11'].get(city, {}).get('utc_fires', []))
            for date in sorted(df['date'].unique()):
                fires = analyze_mod.steady_raisers(df[df['date'] <= date]) is not None
                assert fires is (date.date().isoformat() in expected), (city, date)
                fired += fires
        assert fired, 'guards the guard: a rule that fired nowhere would make this vacuous'

    def test_every_photo_host_line_in_the_extract_is_one_of_the_kinds_the_report_names(self):
        """The classifier on real lines: every raise line that mentions the photo host, classified."""
        scrape = ft.read_scrape_logs(os.path.join(DATA, fpd.FILES['scrape_log']))
        seen = {}
        for lines in scrape.values():
            for line in lines:
                m = ft.RAISE_RE.search(line)
                if m and 'photo host' in line and 'frame disagreement' not in line:
                    seen.setdefault(fpd.fold_kind(line, m.group(1)), set()).add(fpd.is_photo_host_line(line))
        assert seen == {
            'photo host answered 404, not 200, for photosphere <pano> (AF1Qip form): <url>': {True},
            'photo host answered 404, not 200, for photosphere <pano> (CIAB form): <url>': {True},
            'photo host answered 404, not 200, for photosphere <pano> (CIHM form): <url>': {True},
            'pano <pano>: the photo host answered 200 with N bytes that are not a complete JPEG (no SOI first or no '
            'EOI last): <url>': {True},
        }


class TestTheReportMatchesTheArtifact:

    def test_every_table_line_is_in_the_report(self, result):
        with open(REPORT, encoding='utf-8') as f:
            report = f.read()
        missing = [line for line in fpd.tables(result).splitlines() if line and line not in report]
        assert not missing, missing[:5]


class TestTheCommentsNameTheReport:
    """Section 4, test 8."""

    def read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as f:
            return f.read()

    def test_the_todo_and_the_reviewers_figure_are_gone(self):
        runner = self.read('DownloadRunner.py')
        assert 'TODO(#161)' not in runner and "the reviewer's figure" not in runner

    def test_both_threshold_comments_name_the_report(self):
        runner = self.read('DownloadRunner.py')
        for name in ('IMAGE_NO_SUCCESS_MIN_RAISED = ', 'IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS = '):
            comment = runner[:runner.index(name)].rsplit('\n\n', 1)[-1]
            assert '2026-12-08-field20-post-deploy.md' in comment, name

    def test_both_analyzer_constants_name_the_report(self):
        analyzer = self.read('log_analyzer', 'analyze.py')
        for name in ('STEADY_RAISE_MIN_RAISED', 'STEADY_RAISE_NIGHTS'):
            start = analyzer.index(name + ' ')
            block = analyzer[start:analyzer.index('\n\n', start)]
            nxt = [n for n in ('STEADY_RAISE_NIGHTS',) if n != name and n in block[len(name):]]
            block = block[:block.index(nxt[0], len(name))] if nxt else block
            assert '2026-12-08-field20-post-deploy.md' in block, name


# --------------------------------------------------------------------------------------------- the glue, end to end

class SyntheticExtracts:
    """Builds the three packed extracts analyze() reads, in tmp_path, from per-city runs (PR 264 review 1, finding 1).

    Each run is one log.csv row and one scrape.log image run that pair: `raises` is a list of (pano, error,
    seconds or None). The ledger's old downloaded=0 rows are a constant 100, so the seed chain makes `answered`
    known from a city's second paired run on: successes plus 0 permanent verdicts.
    """

    BASE = 100

    def __init__(self):
        self.rows, self.lines, self.queue = [], [], []

    def run(self, city, day, raises, success=0, stopped=True, month=11, hour=19, row_raised=None, row_failed=None,
            extra_lines=()):
        ts = '2026-%02d-%02d %02d:00:00.000000-08:00' % (month, day, hour)
        failed = self.BASE + len(raises)
        skipped = 50
        completed = success + failed + skipped
        total = completed + 10 if stopped else completed
        for pano, error, seconds in raises:
            suffix = '' if seconds is None else ' (after %.1f s)' % seconds
            self.lines.append('%s\tERROR:root:IMAGEDOWNLOAD: Failed to download pano %s due to error %s%s'
                              % (city, pano, error, suffix))
        self.lines.extend('%s\t%s' % (city, line) for line in extra_lines)
        self.lines.append('%s\tDEBUG:root:IMAGEDOWNLOAD: Final result: Completed %d of %d (%d success, 0 fallback '
                          'success, %d failed, %d skipped)' % (city, completed, total, success, failed, skipped))
        row_failed = failed if row_failed is None else row_failed
        fields = [ts, '0', '0', '9', '9', '0', str(success), '0', str(row_failed), str(skipped),
                  str(success + row_failed + skipped), '6'] + [''] * 7
        fields.append(str(len(raises) if row_raised is None else row_raised))
        self.rows.append('%s,%s' % (city, ','.join(fields)))

    def row_only(self, city, day, raised, month=11):
        """A log.csv row with no scrape.log run behind it: an unpaired night."""
        ts = '2026-%02d-%02d 19:00:00.000000-08:00' % (month, day)
        fields = [ts, '0', '0', '9', '9', '0', '1', '0', '100', '50', '151', '6'] + [''] * 7 + [str(raised)]
        self.rows.append('%s,%s' % (city, ','.join(fields)))

    def blackhole(self, cities=('a', 'b')):
        for night in (21, 22):
            for city in cities:
                self.queue.append('2026-11-%02d 19:00:01,000 INFO %s: starting: python DownloadRunner.py' % (night, city))
                self.queue.append('2026-11-%02d 19:03:32,000 ERROR %s: failed (exit 1) in 3.5 min' % (night, city))

    def write(self, directory):
        for role, lines in (('log_csv', self.rows), ('scrape_log', self.lines), ('queue_log', self.queue)):
            with gzip.open(os.path.join(str(directory), fpd.FILES[role]), 'wt', encoding='utf-8') as f:
                f.write(''.join(line + '\n' for line in lines))
        return str(directory)


SLOW = 'tile fetch failed: 500 Server Error'


def photo_host(pano):
    return (pano, 'photo host answered 404, not 200, for photosphere %s (AF1Qip form): https://h/x' % pano, 0.2)


@pytest.fixture(scope='module')
def slow_fleet(tmp_path_factory):
    """A synthetic fleet whose values differ wherever a choice feeding a verdict could go two ways (PR 264 reviews
    1 and 2).

    slowtown: 12 ids raise at 75 s with nothing answered and a max-runtime stop on nights 11-18 to 11-25, beside
    one photo-host answer a night (a different id each night); its 11-19 run also logs the runner's
    images-no-success line. 2 raises and 5 downloads on 11-26; none on 11-27.
    busytown: 3 raises a night beside downloads, so never quiet.
    midtown: 6 then 7 ids at 50 s, nothing answered, on 11-19 and 11-20, and no budget stop.
    outagetown: 2 connect-timeout raises at 210 s on 11-19, nothing answered: an outage, never L's population.
    oncetown: 5 ids at 20 s on 11-19 only, nothing answered; the ids share their names with slowtown's.
    Each city's first run has no seed, so its `answered` is unknown unless it downloaded.
    """
    x = SyntheticExtracts()
    ids = ['SLOW%02d' % i for i in range(12)]
    warning = ('ERROR:root:IMAGEDOWNLOAD: WARNING - all 12 attempted panos raised and none was answered (1 photo-host '
               'answer(s) set aside); nothing was ledgered, so they retry next run. Look at the errors in scrape.log.')
    for day in range(18, 26):
        x.run('slowtown', day, [(p, SLOW, 75.0) for p in ids] + [photo_host('CAoSPH%d' % day)],
              extra_lines=[warning] if day == 19 else ())
    x.run('slowtown', 26, [(p, SLOW, 75.0) for p in ids[:2]], success=5)
    x.run('slowtown', 27, [], success=5)
    for day in (18, 19, 20):
        x.run('busytown', day, [(p, SLOW, 75.0) for p in ('B1', 'B2', 'B3')], success=4)
    mids = ['M%d' % i for i in range(7)]
    for day, n in ((18, 6), (19, 6), (20, 7)):
        x.run('midtown', day, [(p, SLOW, 50.0) for p in mids[:n]], stopped=False)
    outage = ('HTTPSConnectionPool(host=h, port=443): Max retries exceeded with url: /x (Caused by '
              'ConnectTimeoutError(c, Connection to h timed out. (connect timeout=30)))')
    for day in (18, 19):
        x.run('outagetown', day, [('U1', outage, 210.0), ('U2', outage, 210.0)])
    for day, success in ((18, 3), (19, 0), (20, 3)):
        x.run('oncetown', day, [(p, SLOW, 20.0) for p in ids[:5]], success=success)
    x.blackhole()
    return fpd.analyze(x.write(tmp_path_factory.mktemp('slow')))


class TestTheGlueOnASlowQuietCity:
    """Runs into the verdicts' inputs, on cities the real window never had (PR 264 reviews 1 and 2)."""

    def quiet(self, fleet):
        return {(r['city'], r['night']): (r['alarm_raised'], r['label']) for r in fleet['quiet_runs']}

    def test_the_quiet_runs_are_the_nothing_answered_ones_with_an_alarm_raise(self, slow_fleet):
        q = self.quiet(slow_fleet)
        assert {c for c, _ in q} == {'slowtown', 'midtown', 'outagetown', 'oncetown'}, \
            'busytown answers every night; no first run has a seed'
        assert [n for c, n in sorted(q) if c == 'slowtown'] == ['2026-11-%02d' % d for d in range(19, 26)]
        assert {q[k] for k in q if k[0] == 'slowtown'} == {(12, 'same-ids-nightly')}
        assert q[('midtown', '2026-11-19')] == (6, 'varying') and q[('midtown', '2026-11-20')] == (7, 'varying')
        assert q[('oncetown', '2026-11-19')] == (5, 'one-night')
        assert q[('outagetown', '2026-11-19')] == (2, 'one-night')

    def test_uncaught_leaves_out_the_nights_images_no_success_or_rule_11_caught(self, slow_fleet):
        assert slow_fleet['rule11']['slowtown']['fires'] == ['2026-11-24', '2026-11-25']
        assert slow_fleet['checks']['runner_lines'] == slow_fleet['checks']['runner_lines_agree'] == 1
        uncaught = {u['city']: (u['nights'], u['smallest'], u['largest']) for u in slow_fleet['uncaught_sets']}
        assert uncaught == {'slowtown': (4, 12, 12), 'midtown': (2, 6, 7), 'oncetown': (1, 5, 5),
                            'outagetown': (1, 2, 2)}

    def test_l_is_the_largest_runner_mean_over_the_non_outage_quiet_runs(self, slow_fleet):
        L = slow_fleet['L']
        assert (L['seconds'], L['source']) == (75.0, 'largest runner-equivalent mean'), \
            'not 20 (the smallest) and not 210 (the outage run)'
        assert L['distinct_alarm_raisers'] == 12 + 3 + 7 + 2 + 5, 'keyed on (city, pano): oncetown reuses names'
        assert L['quiet_runs'] == 11
        assert (L['answered_unknown_runs'], L['answered_unknown_with_alarm_raise']) == (3, 3)
        assert slow_fleet['blackhole']['U_seconds'] == 210.0
        assert (slow_fleet['blackhole']['stamp_runs'], slow_fleet['blackhole']['stamp_min_seconds'],
                slow_fleet['blackhole']['stamp_max_seconds']) == (4, 211.0, 211.0)

    def test_the_verdicts_follow_from_those_inputs(self, slow_fleet):
        v = slow_fleet['verdicts']
        assert (v['gate']['verdict'], v['gate']['value']) == ('change', 130.0)
        assert v['count_floor']['verdict'] == 'keep'
        assert any('slowtown' in r and 'same-ids-nightly' in r for r in v['count_floor']['reasons'])
        assert v['closes_178']['closes'] is True

    def test_the_two_sweeps(self, slow_fleet):
        assert [(c['floor'], c['runs']) for c in slow_fleet['count_sweep']] == [
            (1, 11), (2, 11), (3, 10), (5, 10), (10, 7), (16, 0), (17, 0)]
        assert [(g['gate_seconds'], g['runs']) for g in slow_fleet['gate_sweep']] == [
            (30.0, 8), (60.0, 8), (90.0, 1), (120.0, 1), (180.0, 1), (210.0, 1)], 'midtown never stopped on budget'

    def test_the_steady_set_is_mixed_and_its_window_inputs_are_taken_at_the_floor(self, slow_fleet):
        (s,) = [s for s in slow_fleet['steady_sets'] if s['city'] == 'slowtown']
        assert s['label'] == 'mixed' and (s['photo_host_lines'], s['other_lines']) == (8, 98) and s['size'] == 2
        assert (s['first_night'], s['streak'], s['ended_night']) == ('2026-11-18', 9, '2026-11-27')
        # Review 1 nit 5: at the floor of 3 the set is 8 nights and ends on 11-26, where field 20 fell to 2.
        assert s['runs_at_floor'] == [['2026-11-18', '2026-11-25', 8, '2026-11-26']]

    def test_the_window_rule_sees_our_changes_inside_the_streak(self, slow_fleet):
        window = slow_fleet['verdicts']['rule11']['window']
        assert window['verdict'] == 'keep'
        assert ('slowtown: 8 nights at or above the floor, ended 2026-11-26, but our side changed on 2026-11-18, '
                '2026-11-24: keep') in window['reasons']

    def test_the_seconds_table_holds_every_kind_on_both_hosts(self, slow_fleet):
        rows = {(r['kind'], r['host']): (r['n'], r['median'], r['unsuffixed']) for r in slow_fleet['seconds']}
        slow = fpd.fold_kind('x due to error ' + SLOW, 'x')
        assert rows[(slow, 'new')] == (12 * 2 + 2, 75.0, 0)
        assert rows[(slow, 'old')][0] == 12 * 6 + 9 + 19 + 15
        assert rows[('photo-host answer', 'old')] == (6, 0.2, 0) and rows[('photo-host answer', 'new')] == (2, 0.2, 0)


class TestTheWindowRuleOnEveryRunAtTheFloor:
    """Review 2, should-fix B and Gemini's finding 1: a set can hold several runs at or above the floor, and the
    window rule judges each (section 5: 'a set at or above the floor lasted 7 to 9 ... nights and then ended')."""

    DAYS = f20.calendar('2026-11-18', '2026-12-31')

    def sets(self, values):
        nights = {d: {'raised': v} for d, v in zip(self.DAYS, values) if v is not None}
        out = fpd.steady_sets(nights, self.DAYS[:len(values)], {})
        for s in out:
            s['city'] = 'x'
        return out

    def test_every_run_at_the_floor_inside_the_set_and_none_outside_it(self):
        first, second = self.sets([1, 1] + [13] * 8 + [2] + [13] * 3 + [0] + [4] * 7)
        d = self.DAYS
        assert first['runs_at_floor'] == [[d[2], d[9], 8, d[10]], [d[11], d[13], 3, d[14]]]
        assert second['runs_at_floor'] == [[d[15], d[21], 7, None]]

    def test_a_qualifying_run_is_not_shadowed_by_a_longer_one(self):
        """Gemini's case: 8 nights at 5 with our changes inside, 2, then 7 nights at 5 with none, then 2."""
        (s,) = self.sets([5] * 8 + [2] + [5] * 7 + [2])
        v = fpd.rule11_verdict([s], earlier_sizes=(), our_changes=('2026-11-18', '2026-11-24'))['window']
        assert (v['verdict'], v['value']) == ('change', 8)
        assert v['reasons'] == ['x: 8 nights at or above the floor, ended 2026-11-26, but our side changed on '
                                '2026-11-18, 2026-11-24: keep; x: 7 nights at or above the floor, then ended '
                                '2026-12-04 with no change on our side: lengthen the window to 8']

    def test_a_run_is_judged_from_its_own_first_night(self):
        (s,) = self.sets([1] * 3 + [5] * 7 + [2])
        assert s['first_night'] == '2026-11-18' and s['runs_at_floor'][0][0] == '2026-11-21'
        v = fpd.rule11_verdict([s], earlier_sizes=(), our_changes=('2026-11-19',))['window']
        assert (v['verdict'], v['value']) == ('change', 8), "11-19 is in the set, not in the run"

    def test_two_qualifying_runs_propose_the_longer_window(self):
        (s,) = self.sets([5] * 7 + [2] + [5] * 9 + [2])
        v = fpd.rule11_verdict([s], earlier_sizes=(), our_changes=())['window']
        assert (v['verdict'], v['value']) == ('change', 10)

    def test_a_reduced_set_with_no_run_at_the_floor_is_below_it_whatever_its_size(self):
        s = {'city': 'x', 'label': 'varying', 'size': 5, 'streak': 8, 'first_night': '2026-11-18',
             'ended_night': '2026-11-26', 'kinds': [], 'runs_at_floor': []}
        assert fpd.rule11_verdict([s], earlier_sizes=())['window']['reasons'] == ['x: below the floor: keep']


class TestTheStampTiming:
    """Gemini's findings 2 and 3 on blackhole()'s stamp timing."""

    def test_only_a_result_line_ends_a_run(self):
        lines = ['2026-11-21 19:00:01,000 INFO a: starting: x', '2026-11-21 19:00:05,000 ERROR a: failed to acquire lock',
                 '2026-11-21 19:03:32,000 ERROR a: failed (exit 1) in 3.5 min']
        h = fpd.blackhole(lines)
        assert (h['stamp_runs'], h['stamp_min_seconds']) == (1, 211.0)

    def test_a_result_without_its_own_start_is_not_timed(self):
        lines = ['2026-11-20 19:00:01,000 INFO b: starting: x', '2026-11-20 19:01:01,000 INFO b: ok (exit 0) in 1.0 min',
                 '2026-11-21 19:03:32,000 ERROR b: failed (exit 1) in 3.5 min']
        h = fpd.blackhole(lines)
        assert (h['lines'], h['stamp_runs'], h['stamp_min_seconds']) == (1, 0, None)

    def test_a_run_that_did_not_fail_is_not_timed(self):
        """U bounds a request that never connects; a clean 60 s city on the same night is not one."""
        lines = ['2026-11-21 19:00:01,000 INFO a: starting: x', '2026-11-21 19:01:01,000 INFO a: ok (exit 0) in 1.0 min',
                 '2026-11-21 19:01:02,000 INFO b: starting: x', '2026-11-21 19:04:33,000 ERROR b: failed (exit 1) in 3.5 min']
        h = fpd.blackhole(lines)
        assert (h['lines'], h['stamp_runs'], h['stamp_min_seconds'], h['stamp_max_seconds']) == (1, 1, 211.0, 211.0)


@pytest.fixture(scope='module')
def fallback_fleet(tmp_path_factory):
    """fallbacktown downloads every night, so no run is quiet, while X, W and Y raise at 10, 30 and 50 s on all six
    nights and Z once with no seconds. torntown: field 20 of 1 on seven nights, but only the last pass of its last
    night pairs (the pass before it disagrees with its row), so that night is not attributed."""
    x = SyntheticExtracts()
    for day in range(18, 24):
        extra = [('Z', SLOW, None)] if day == 20 else []
        x.run('fallbacktown', day, [('X', SLOW, 10.0), ('W', SLOW, 30.0), ('Y', SLOW, 50.0)] + extra, success=3)
    for day in range(18, 24):
        x.row_only('torntown', day, 1)
    x.run('torntown', 24, [photo_host('CAoSPT1')], success=1, row_failed=103)    # does not pair
    x.run('torntown', 24, [photo_host('CAoSPT1')], success=1, hour=22)
    x.blackhole()
    return fpd.analyze(x.write(tmp_path_factory.mktemp('fallback')))


class TestTheGlueWithNoQuietRun:

    def test_l_falls_back_to_the_p90_of_ids_raising_every_night(self, fallback_fleet):
        L = fallback_fleet['L']
        assert fallback_fleet['quiet_runs'] == []
        assert L['seconds'] == 50.0, 'the p90 of six each of 10, 30 and 50 s; the median would be 30'
        assert L['source'] == 'p90 per-raise seconds of ids raising every night (n = 18)', \
            'Z raised on one night only, and has no seconds'

    def test_an_unsuffixed_raise_is_counted_never_read_as_0(self, fallback_fleet):
        (row,) = [r for r in fallback_fleet['seconds'] if r['kind'] != 'photo-host answer']
        assert (row['n'], row['unsuffixed'], row['median']) == (18, 1, 30.0)

    def test_a_night_with_an_unpaired_pass_is_not_attributed(self, fallback_fleet):
        assert fallback_fleet['alignment']['torntown']['mismatch'] is not None
        (s,) = [s for s in fallback_fleet['steady_sets'] if s['city'] == 'torntown']
        assert (s['streak'], s['nights_attributed'], s['label']) == (7, 0, 'unattributed')


@pytest.fixture(scope='module')
def report():
    """The report's text with its hard wraps undone, so a phrase that wraps still matches."""
    with open(REPORT, encoding='utf-8') as f:
        return ' '.join(f.read().split())


class TestTheProseNumbersOfSectionH:
    """Review 2, nit e: the numbers section H states in prose, each held to what it is derived from."""

    def test_the_stamp_range_and_run_count(self, result, report):
        h = result['blackhole']
        stated = 'the %d runs took %s to %s s' % (h['stamp_runs'], fmt_s(h['stamp_min_seconds']),
                                                 fmt_s(h['stamp_max_seconds']))
        assert stated == 'the 118 runs took 210.8 to 211.2 s' and stated in report

    def test_the_retry_arithmetic(self, report):
        """Six attempts and 30 s of backoff, from the pano-list session's own Retry; instant refusals cost ~31 s."""
        from urllib3.util.retry import Retry
        retry, sleeps = Retry(total=5, connect=5, read=0, backoff_factor=1), []
        for _ in range(5):
            retry = retry.increment(error=ConnectionError('x'))
            sleeps.append(retry.get_backoff_time())
        assert len(sleeps) + 1 == 6 and sum(sleeps) == 30
        assert 6 * 30 + sum(sleeps) == 210
        assert 'six attempts at 30 s plus about 30 s of backoff sleeps is 210 s' in report
        assert 'Attempts refused at once would have cost about 31 s' in report

    def test_the_roster_checks_gaps(self, report):
        import datetime
        with gzip.open(os.path.join(DATA, fpd.FILES['queue_log']), 'rt', encoding='utf-8') as f:
            lines = [ln for ln in f if 'served no roster ([Errno 101] Network is unreachable)' in ln]
        gaps = []
        for night in fpd.BLACKHOLE_NIGHTS:
            ts = [datetime.datetime.strptime(ln[:23], '%Y-%m-%d %H:%M:%S,%f') for ln in lines
                  if f20.queue_night_of(ln[:19]) == night]
            assert len(ts) == 3, night
            gaps += [(b - a).total_seconds() for a, b in zip(ts, ts[1:])]
        assert len(gaps) == 4 and all(30.05 <= g <= 30.08 for g in gaps), gaps
        assert '30.05 to 30.08 s apart' in report


def fmt_s(x):
    return '%.1f' % x
