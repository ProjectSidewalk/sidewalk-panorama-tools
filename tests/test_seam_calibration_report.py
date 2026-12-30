"""reports/scripts/seam_calibration.py and reports/2026-12-30-seam-calibration.md (#274, the open-seam limit).

The code is tested on hand-written rows and a small fake store, because the committed artifact was made by the
current code and cannot catch a fault in it (.claude/rules/desk-studies.md).
"""

import csv
import datetime
import os
import subprocess
import sys

import pytest
from PIL import Image

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'reports', 'scripts')
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
import seam_calibration as study  # noqa: E402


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
