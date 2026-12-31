"""reports/scripts/seam_calibration.py and reports/2026-12-30-seam-calibration.md (#274, the open-seam limit).

The code is tested on hand-written rows and a small fake store, because the committed artifact was made by the
current code and cannot catch a fault in it (.claude/rules/desk-studies.md).
"""

import csv
import datetime
import json
import os
import subprocess
import sys

import pytest
from PIL import Image

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'reports', 'scripts')
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
import seam_calibration as study  # noqa: E402

from downloaders import common  # noqa: E402


def pid(i, prefix='p'):
    """A 22-character id, the GSV form id_form expects."""
    return (prefix + '%d' % i).ljust(22, 'x')


def row(seam, stored=(16384, 8192), recorded=(16384, 8192), city='a', pano_id=None):
    return {'city': city, 'pano_id': pano_id or pid(int(seam * 100)), 'seam': seam, 'stored': stored,
            'recorded': recorded}


class TestTheRule:
    def test_the_limit_is_strict(self):
        assert not study.flagged(20.0) and study.flagged(20.0001)

    def test_no_flag_adopts(self):
        assert study.decide([row(3.0), row(20.0)], {}) == ('adopt', 0)

    def test_a_correct_flag_still_adopts_and_a_false_one_goes_to_the_owner(self):
        rows = [row(3.0), row(25.0), row(40.0)]
        keys = [(r['city'], r['pano_id']) for r in rows]
        assert study.decide(rows, {keys[1]: 'open', keys[2]: 'open'}) == ('adopt', 0)
        assert study.decide(rows, {keys[1]: 'open', keys[2]: 'closed'}) == ('owner', 1)

    def test_a_flag_nobody_looked_at_decides_nothing(self):
        rows = [row(25.0), row(40.0)]
        assert study.decide(rows, {('a', rows[0]['pano_id']): 'closed'}) == ('unjudged', None)

    def test_a_verdict_outside_the_two_is_refused(self, tmp_path):
        path = tmp_path / 'verdicts.csv'
        path.write_text('city,pano_id,verdict\na,x,maybe\n')
        with pytest.raises(ValueError, match='maybe'):
            study.load_verdicts(str(path))

    def test_the_labels(self):
        assert study.label(row(1, stored=(13312, 6656))) == 'truncated'
        assert study.label(row(1)) == 'whole'
        assert study.label(row(1, stored=(13312, 6656), recorded=(13312, 6656))) == 'whole'
        assert study.label(row(1, stored=(13312, 6656), recorded=None)) == 'other'
        assert study.label(row(1, stored=(16384, 8192), recorded=(13312, 6656))) == 'other'

    def test_describe_sets_aside_a_pano_with_no_seam(self):
        assert study.describe([row(1.0), row(3.0), row(float('nan'), pano_id='n')]) == {
            'panos': 3, 'no_seam': 1, 'min': 1.0, 'median': 1.0, 'p95': 3.0, 'p99': 3.0, 'max': 3.0}
        assert study.describe([]) == {'panos': 0, 'no_seam': 0}


@pytest.fixture
def store(tmp_path):
    """Two sampled cities and one pilot city, 64x32 frames; `a` has one absent file and one cut short."""
    root, lists = tmp_path / 'store', tmp_path / 'lists'
    lists.mkdir()
    for city, ids in (('a', [pid(i) for i in range(8)]), ('b', [pid(0), pid(1, 'q')]), ('spgg', [pid(9)])):
        with open(lists / (city + '.worklist.csv'), 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['pano_id', 'width', 'height'])
            writer.writerows([(i, 64, 32) for i in ids] + [('CAoS' + 'z' * 18, 64, 32), (pid(77), '', '')])
        for i in ids:
            if (city, i) == ('a', pid(7)):
                continue
            path = root / city / i[:2] / (i + '.jpg')
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new('RGB', (48, 24) if (city, i) == ('a', pid(6)) else (64, 32), (90, 90, 90)).save(path)
    return root, lists


def draw(store, tmp_path, name='1', per_city=200):
    root, lists = store
    devices = lambda p: 1 if os.path.realpath(p).startswith(os.path.realpath(root)) else 2  # noqa: E731
    farm, out = tmp_path / ('farm' + name), tmp_path / ('out' + name)
    return study.frame(str(root), str(lists), str(farm), str(out), per_city, devices), farm, out


class TestTheDraw:
    def test_whole_gsv_panos_only_once_each_and_no_pilot_city(self, store, tmp_path):
        doc, farm, out = draw(store, tmp_path)
        assert set(doc['cities']) == {'a', 'b'}
        assert doc['cities']['a'] == {'gsv_records': 8, 'drawn': 6,
                                      'passed_over': {'absent': 1, 'not_the_recorded_frame': 1}}
        # pid(0) is on both stores and was drawn for `a`, the earlier city.
        assert doc['cities']['b'] == {'gsv_records': 2, 'drawn': 1, 'passed_over': {'drawn_for_an_earlier_city': 1}}
        with open(out / 'sample.csv', newline='') as f:
            assert len(list(csv.DictReader(f))) == doc['drawn'] == 7
        assert os.path.islink(farm / 'a' / 'p0' / (pid(0) + '.jpg'))

    def test_the_draw_is_seeded_capped_and_happens_once(self, store, tmp_path):
        one, _, out1 = draw(store, tmp_path, '1', per_city=3)
        two, _, out2 = draw(store, tmp_path, '2', per_city=3)
        assert one['cities']['a']['drawn'] == 3
        assert (out1 / 'sample.csv').read_text() == (out2 / 'sample.csv').read_text()
        with pytest.raises(SystemExit, match='refusing to draw again'):
            draw(store, tmp_path, '1', per_city=3)

    def test_each_city_has_its_own_shuffle(self, tmp_path):
        records = [(pid(i), (64, 32)) for i in range(40)]
        (tmp_path / 'a').mkdir(), (tmp_path / 'b').mkdir()
        for city in 'ab':
            for i, _ in records:
                (tmp_path / city / i[:2]).mkdir(exist_ok=True)
                (tmp_path / city / i[:2] / (i + '.jpg')).touch()
        picks = [study.draw_city(city, records, str(tmp_path), set(), 10, lambda path: (64, 32))[0] for city in 'ab']
        assert len(picks[0]) == len(picks[1]) == 10 and picks[0] != picks[1]

    def test_an_output_inside_the_store_is_refused(self, store, tmp_path):
        root, lists = store
        with pytest.raises(Exception, match='inside the store'):
            study.frame(str(root), str(lists), str(root / 'farm'), str(tmp_path / 'o'))


class TestTheSweepAndTheJoin:
    MORNING = staticmethod(lambda: datetime.datetime(2026, 12, 30, 9, 0))

    def test_the_production_sweep_measures_every_sampled_pano(self, store, tmp_path):
        _, farm, out = draw(store, tmp_path)
        assert study.sweep(str(farm), str(out), '18:15', now=self.MORNING) == 0
        rows = study.collect(str(out))
        assert len(rows) == 7 and {r['seam_mae'] for r in rows} == {'0.0000'}
        path = tmp_path / 'x.csv.gz'
        study.write_rows(str(path), rows)
        assert [r['pano_id'] for r in study.load_rows(str(path))] == [r['pano_id'] for r in rows]

    def test_a_missing_ledger_row_is_refused(self, store, tmp_path):
        _, farm, out = draw(store, tmp_path)
        study.sweep(str(farm), str(out), '18:15', now=self.MORNING)
        ledger = out / 'ledgers' / 'a' / 'black_bands.csv'
        ledger.write_text('\n'.join(ledger.read_text().splitlines()[:-1]) + '\n')
        with pytest.raises(SystemExit, match='1 sampled panos have no ledger row'):
            study.collect(str(out))

    def test_a_ledger_row_outside_the_sample_is_refused(self, store, tmp_path):
        _, farm, out = draw(store, tmp_path)
        study.sweep(str(farm), str(out), '18:15', now=self.MORNING)
        ledger = out / 'ledgers' / 'a' / 'black_bands.csv'
        lines = ledger.read_text().splitlines()
        ledger.write_text('\n'.join(lines + [pid(99) + lines[-1][22:]]) + '\n')
        with pytest.raises(SystemExit, match='1 ledger rows are not in the sample'):
            study.collect(str(out))

    def test_a_sampled_pano_that_is_not_whole_stops_the_reduction(self, tmp_path):
        whole = dict(city='a', pano_id=pid(1), recorded_w=16384, recorded_h=8192, width=16384, height=8192,
                     bottom_band=0, right_band=0, seam_mae=2.0)
        study.write_rows(str(tmp_path / 'pilot.csv.gz'), [whole])
        study.write_rows(str(tmp_path / 'sample.csv.gz'), [whole])
        assert study.reduce(str(tmp_path))['decision']['outcome'] == 'adopt'
        study.write_rows(str(tmp_path / 'sample.csv.gz'), [whole, dict(whole, pano_id=pid(2), width=13312, height=6656)])
        with pytest.raises(ValueError, match='not stored at its recorded frame'):
            study.reduce(str(tmp_path))

    def test_a_closed_window_or_a_failing_city_is_not_a_clean_sweep(self, tmp_path):
        (tmp_path / 'farm' / 'a').mkdir(parents=True)
        calls = []

        def runner(command, **_):
            calls.append(command)
            return subprocess.CompletedProcess(command, 1)
        farm, out = str(tmp_path / 'farm'), str(tmp_path / 'out')
        assert study.sweep(farm, out, '09:02', runner=runner, now=self.MORNING) == 1 and calls == []
        assert study.sweep(farm, out, '10:00', runner=runner, now=self.MORNING) == 1
        assert calls[0][calls[0].index('--max-runtime') + 1] == '60'


REPORT = os.path.join(study.REPO_ROOT, 'reports', '2026-12-30-seam-calibration.md')


def committed():
    with open(study.ARTIFACT, encoding='utf-8') as f:
        return json.load(f)


def frame_doc():
    with open(os.path.join(study.DATA, 'frame.json'), encoding='utf-8') as f:
        return json.load(f)


class TestTheCommittedRun:
    def test_the_artifact_is_what_the_raw_files_reduce_to(self):
        assert study.reduce() == committed()

    def test_the_sample_is_the_frozen_draw(self):
        """Every drawn pano was measured, in the city it was drawn for, and none twice."""
        doc, rows = frame_doc(), study.load_rows(os.path.join(study.DATA, 'sample.csv.gz'))
        counts = {}
        for r in rows:
            counts[r['city']] = counts.get(r['city'], 0) + 1
        assert counts == {c: v['drawn'] for c, v in doc['cities'].items() if v['drawn']}
        assert len({r['pano_id'] for r in rows}) == len(rows) == doc['drawn']
        assert (doc['per_city'], doc['seed_prefix'], doc['pilot_cities_excluded']) == (
            study.PER_CITY, study.SEED_PREFIX, list(study.PILOT_CITIES))
        assert not set(counts) & set(study.PILOT_CITIES)

    def test_a_city_below_the_quota_gave_all_it_had(self):
        for city, v in frame_doc()['cities'].items():
            if v['drawn'] < study.PER_CITY:
                assert v['drawn'] + sum(v['passed_over'].values()) == v['gsv_records'], city

    def test_production_ships_the_limit_the_rule_adopted(self):
        assert committed()['decision']['outcome'] == 'adopt'
        assert common.SEAM_OPEN_MAE == study.CANDIDATE == committed()['candidate']


def december():
    """{form: December 2026 downloads}, from the cities' image ledgers at 2026-12-30."""
    out = {}
    with open(os.path.join(study.DATA, 'december_downloads.csv'), newline='', encoding='utf-8') as f:
        for r in csv.DictReader(f):
            assert '2026-12-01' <= r['day_utc'] <= '2026-12-30'
            out[r['form']] = out.get(r['form'], 0) + int(r['downloads'])
    return out


def sweep_times():
    """(start, end) HH:MM Pacific of the committed sweep log."""
    with open(os.path.join(study.DATA, 'sweep.txt'), encoding='utf-8') as f:
        lines = f.read().splitlines()
    assert 'SWEEP DONE; not clean: none' in lines
    return tuple(next(line[11:16] for line in lines if line.endswith(end)) for end in ('-08:00 sweep', '-08:00 collect'))


def expected_lines(d, doc):
    """Every row and sentence of the results that carries a number, built from the artifact."""
    sample, pilot = d['sample'], d['pilot']
    lines = ['| %s | %d | %.2f | %.2f | %.2f | %.2f | %.2f |' % (
        name, v['panos'], v['min'], v['median'], v['p95'], v['p99'], v['max'])
        for name, v in (('sample, whole', sample), ('pilot, whole', pilot['whole']),
                        ('pilot, truncated', pilot['truncated']))]
    lines += ['| %s | %d | %d | %d |' % (t, sample['flagged_at'][t], pilot['whole']['flagged_at'][t],
                                        pilot['truncated']['missed_at'][t])
              for t in ('%g' % limit for limit in study.LIMITS)]
    empty = sum(1 for v in doc['cities'].values() if v['gsv_records'] == 0)
    short = sorted((c, v['drawn']) for c, v in doc['cities'].items() if 0 < v['drawn'] < study.PER_CITY)
    bound, cut = d['decision']['false_flag_upper_95_per_10000'], pilot['truncated']
    missed = cut['missed_at']['%g' % study.CANDIDATE]
    whole = sample['panos'] + pilot['whole']['panos']
    assert max(sample['max'], pilot['whole']['max']) < study.CANDIDATE - 7
    return lines + [
        'The draw took %d whole panos from %d cities; %d more cities have no GSV record with a width and height, and '
        '%d gave all they had (%s)'
        % (sample['panos'], sample['cities'], empty, len(short), ', '.join('%s %d' % s for s in short)),
        "The highest, %.2f, is also above the pilot's lowest truncated pano (%.2f)" % (sample['max'], cut['min']),
        'The sweep ran on the production host from %s to %s Pacific' % sweep_times(),
        'recorded at 3328×1664, is neither whole nor truncated and is left out of the tables; it reads %.2f'
        % pilot['other']['max'],
        '**The rule adopts %d.** No sampled pano is over it' % study.CANDIDATE,
        '**The limit under test is %d**, strictly over.' % study.CANDIDATE,
        'The %d truncated ones read %.2f to %.2f, the %d whole ones %.2f to %.2f.' % (
            cut['panos'], cut['min'], cut['max'], pilot['whole']['panos'], pilot['whole']['min'],
            pilot['whole']['max']),
        'Zero in %d puts the rate under %.2f per 10,000 (one-sided 95%%), in a sample' % (sample['panos'], bound),
        'December 2026 had %d GSV downloads by the 30th' % december()['gsv'],
        "the entry's 47,000 is all sources, %d)" % sum(december().values()),
        'the bound would still allow %d false flags a month' % round(december()['gsv'] / 1e4 * bound),
        'nothing in %d whole panos, sample and pilot together, comes within 7 of the limit' % whole,
        "misses %d of the pilot's %d truncated panos (%.1f%%)" % (missed, cut['panos'], 100.0 * missed / cut['panos']),
    ]


class TestReportMatchesTheArtifact:
    def test_the_pilots_photospheres_are_counted_in_the_report(self):
        rows = [r for r in study.load_rows(os.path.join(study.DATA, 'pilot.csv.gz')) if r['pano_id'].startswith('CAoS')]
        assert {study.label(r) for r in rows} == {'whole'}
        with open(REPORT, encoding='utf-8') as f:
            assert ("The pilot's whole panos include %d user photospheres, which the sample leaves out; they read %.2f "
                    "at most." % (len(rows), max(r['seam'] for r in rows))) in ' '.join(f.read().split())

    @pytest.mark.parametrize('line', expected_lines(committed(), frame_doc()))
    def test_the_line_is_in_the_report(self, line):
        with open(REPORT, encoding='utf-8') as f:
            assert line in ' '.join(f.read().split())

    def test_the_overlap_the_report_states(self):
        d = committed()
        assert d['sample']['max'] > d['pilot']['truncated']['min'] and d['flagged'] == []
        assert d['pilot']['other']['panos'] == 1 and d['sample']['flagged_at']['15'] == 0
        with open(REPORT, encoding='utf-8') as f:
            assert '**15 would also have passed**' in f.read()

    @pytest.mark.parametrize('path, phrase', [
        ('docs/ops.md', '`common.SEAM_OPEN_MAE` (%d, strict'),
        ('.claude/rules/store-repair.md', '`common.SEAM_OPEN_MAE` (%d, `reports/'),
        ('reports/README.md', '**A stitch whose seam MAE is over %d is flagged'),
        ('reports/2026-12-21-truncated-panos-postmortem.md', '**The seam threshold.** Closed 2026-12-30: %d, by'),
    ])
    def test_the_docs_name_the_shipped_limit(self, path, phrase):
        with open(os.path.join(study.REPO_ROOT, path), encoding='utf-8') as f:
            assert phrase % common.SEAM_OPEN_MAE in f.read()

    def test_the_index_row(self):
        d = committed()
        cut = d['pilot']['truncated']
        with open(os.path.join(study.REPO_ROOT, 'reports', 'README.md'), encoding='utf-8') as f:
            text = f.read()
        assert 'none of %d whole GSV panos from %d cities is over it (highest %.2f; under %.2f false flags per 10,000' % (
            d['sample']['panos'], d['sample']['cities'], d['sample']['max'],
            d['decision']['false_flag_upper_95_per_10000']) in text
        assert "misses %d of the pilot's %d truncated panos (%.1f%%)" % (
            cut['missed_at']['20'], cut['panos'], 100.0 * cut['missed_at']['20'] / cut['panos']) in text
