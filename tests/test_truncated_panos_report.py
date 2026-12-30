"""reports/2026-12-21-truncated-panos-postmortem.md against its committed artifact (#274).

Every count in the report outside "Wrong turns" is computed here from reports/data/2026-12-21-truncated-panos.json and must
appear in the markdown (the desk-study rule: a report table is the one place a plausible number has no
compiler). The code-level pins the report cites are elsewhere: TestTheSeamMeasurement in test_black_bands.py,
and the image-phase regression in test_gsv_photometa_zoom.py.
"""

import datetime
import json
import os
import re
import sys

import numpy as np
import pytest
from PIL import Image

from downloaders import common

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'reports', 'scripts')
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
import truncated_panos  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT = os.path.join(ROOT, 'reports', '2026-12-21-truncated-panos-postmortem.md')
DATA = os.path.join(ROOT, 'reports', 'data', '2026-12-21-truncated-panos.json')
SAMPLE_PANO = os.path.join(ROOT, 'samples', 'sample_pano.jpg')

# The candidate pair: stored 13312x6656, recorded 16384x8192 (refetch_panos.TRUNCATED_FRAMES).
LIVE_CITY = 'pittsburgh-pa'


def _load():
    with open(DATA, encoding='utf8') as f:
        return json.load(f)


@pytest.fixture(scope='module')
def data():
    return _load()


@pytest.fixture(scope='module')
def report():
    with open(REPORT, encoding='utf8') as f:
        return f.read()


def appears(value, text):
    """`value` occurs in `text` as a whole number, not inside a longer token: '70' must not match inside spgg's
    34707 (#277 review 1, S3), '277' inside '#277' or '7' inside the commit `7e0b4a2` (review 2, S1). Refused
    on the left: a word character, '#', '.', a backtick; on the right: a word character, a backtick, or a dot
    followed by a digit (so a sentence's full stop is fine)."""
    return re.search(r'(?<![\w#.`])%s(?![\w`]|\.\d)' % re.escape(str(value)), text) is not None


def months_before(data, end):
    return sum(n for d in data['cities'].values() for m, n in d['candidate_mtime_months'].items() if m < end)


def months_from(data, start):
    return sum(n for d in data['cities'].values() for m, n in d['candidate_mtime_months'].items() if m >= start)


def months_in(data, month):
    return sum(d['candidate_mtime_months'].get(month, 0) for d in data['cities'].values())


def would_fetch(data):
    return {city: d['outcomes'].get('would_fetch', 0) for city, d in data['cities'].items()}


def figures(data):
    """Every number the report quotes, computed from the artifact. Keys name what each one is."""
    fetch = would_fetch(data)
    remaining = sum(fetch.values())
    live = data['live'][LIVE_CITY]['outcomes']
    live_total = sum(live.values())
    lost = live['gone'] + live['mismatch']
    everywhere = {k: sum(v['outcomes'][k] for v in data['live'].values()) for k in truncated_panos.STATUSES}
    all_run = sum(everywhere.values())
    out = {
        'cities swept': len(data['cities']),
        'records considered, all cities': sum(d['considered'] for d in data['cities'].values()),
        'cities with no candidate': sum(1 for c, n in fetch.items() if n == 0 and c != LIVE_CITY),
        'remaining to try': remaining,
        'with the live city': remaining + live_total,
        'live recovered': live['recovered'], 'live gone': live['gone'], 'live mismatch': live['mismatch'],
        'live total': live_total, 'live lost': lost,
        'live recovered %': '%.1f%%' % (100.0 * live['recovered'] / live_total),
        'live lost %': '%.1f%%' % (100.0 * lost / live_total),
        'cdmx 2021-08': data['cities']['cdmx']['candidate_mtime_months']['2021-08'],
        # The mtime eras of the dated candidates, split where the code that sized the grid changed on master
        # (2021-03: Google's XML metadata or its fallback before, the hardcoded default from 2021-03-19).
        'dated before 2021-03': months_before(data, '2021-03'),
        'dated 2021-03': months_in(data, '2021-03'),
        'dated from 2021-04': months_from(data, '2021-04'),
        'records absent': sum(d['outcomes'].get('absent', 0) for d in data['cities'].values()),
        # Ledgered records are dropped before any file is opened (refetch_store's skipped_ledgered), so
        # pittsburgh-pa's 396 were not read (#277 review 2, S2).
        'files read': sum(d['considered'] - d['outcomes'].get('absent', 0) - d['outcomes'].get('skipped_ledgered', 0)
                          for d in data['cities'].values()),
        'cities with no record': sum(1 for d in data['cities'].values() if d['considered'] == 0),
        'seattle-wa considered': data['cities']['seattle-wa']['considered'],
        'live kept first month': min(data['live'][LIVE_CITY]['kept_mtime_months']),
        'live kept last month': max(data['live'][LIVE_CITY]['kept_mtime_months']),
        'distinct ids committed': data['id_lists_overall']['distinct_ids'],
        'recovered, all cities': everywhere['recovered'], 'gone, all cities': everywhere['gone'],
        'mismatch, all cities': everywhere['mismatch'],
        'recovered %, all cities': '%.1f%%' % (100.0 * everywhere['recovered'] / all_run),
        'stay truncated': everywhere['gone'] + everywhere['mismatch'],
        'stay truncated %': '%.1f%%' % (100.0 * (everywhere['gone'] + everywhere['mismatch']) / all_run),
    }
    for city, n in fetch.items():
        if n:
            out['%s considered' % city] = data['cities'][city]['considered']
            out['%s would_fetch' % city] = n
            months = sorted(data['cities'][city]['candidate_mtime_months'])
            out['%s first month' % city], out['%s last month' % city] = months[0], months[-1]
    for city, v in data['live'].items():
        for status, n in v['outcomes'].items():
            out['%s %s' % (city, status)] = n
        out['%s recovered %%' % city] = '%.1f%%' % (100.0 * v['outcomes']['recovered'] / v['ids'])
    out['%s considered' % LIVE_CITY] = data['cities'][LIVE_CITY]['considered']
    return out


class TestTheArtifact:
    def test_every_city_of_the_manifest_was_swept(self, data):
        assert len(data['cities']) == 62

    def test_the_live_city_read_skipped_ledgered_in_the_dry_run_for_exactly_its_live_total(self, data):
        """pittsburgh-pa was run live first, so the dry run saw its candidates as ledgered: the two numbers are
        the same population, which is why the report may add them."""
        live_total = sum(data['live'][LIVE_CITY]['outcomes'].values())
        assert data['cities'][LIVE_CITY]['outcomes']['skipped_ledgered'] == live_total

    def test_no_dated_candidate_was_written_after_2021(self, data):
        """#274's acceptance check: a candidate written after the frame checks (2026-09-26) would mean a writer
        path they do not cover. The report's claim is stronger - nothing after 2021-10. The dry run dates the
        three dry-run cities' candidates; pittsburgh-pa's were not opened there (skipped_ledgered), so its date
        comes from the 326 it kept, stat-ed at capture (#277 review 1, S2). Its 70 recovered files carry their
        repair date and say nothing about when the corner was written."""
        months = [m for d in data['cities'].values() for m in d['candidate_mtime_months']]
        assert months and max(months) <= '2021-10'
        assert data['cities'][LIVE_CITY]['candidate_mtime_months'] == {}
        kept = data['live'][LIVE_CITY]['kept_mtime_months']
        assert kept and max(kept) <= '2021-10'
        live = data['live'][LIVE_CITY]['outcomes']
        assert sum(kept.values()) == live['gone'] + live['mismatch']

    def test_the_committed_artifact_is_what_the_raw_files_reduce_to(self, data):
        """The artifact is regenerated, never edited: reports/scripts/truncated_panos.py over the committed raw
        outputs gives it exactly."""
        assert truncated_panos.reduce() == data

    def test_each_id_list_is_its_citys_candidates(self, data):
        """The labelled set: one id per candidate the dry run counted (pittsburgh-pa's, the ones it ledgered),
        and nothing for a city without candidates."""
        for city, d in data['cities'].items():
            expected = d['outcomes'].get('would_fetch', 0) + (d['outcomes'].get('skipped_ledgered', 0)
                                                               if city == LIVE_CITY else 0)
            assert data['live'].get(city, {'ids': 0})['ids'] == expected, city
            if city in data['live']:
                assert sum(data['live'][city]['outcomes'].values()) == expected, city

    def test_every_row_not_recovered_was_written_by_2021_10(self):
        """Only a recovered file may be newer than the corners: a kept one is the corner itself. read_ids refuses
        a row without a real date, so an empty one cannot pass here as '' <= '2021-10' (#277 closing check 3, S2)."""
        for city, rows in truncated_panos.city_ids().items():
            for r in rows:
                if r['status'] == 'recovered':
                    assert r['stored_mtime'] >= '2026-12-17', (city, r['pano_id'], r['stored_mtime'])
                else:
                    assert r['stored_mtime'][:7] <= '2021-10', (city, r['pano_id'], r['stored_mtime'])

    def test_the_lists_share_exactly_one_id(self, data):
        """9803 rows are 9802 distinct ids: one pano has a stored file in both cdmx and columbus-oh (#277
        closing check 2, S3). A second shared id should be noticed, not concatenated over."""
        overall = data['id_lists_overall']
        assert overall['rows'] == sum(v['ids'] for v in data['live'].values())
        assert overall['in_more_than_one_list'] == {'28IlhbgmzyrcaFGbjOETTw': ['cdmx', 'columbus-oh']}
        assert overall['distinct_ids'] == overall['rows'] - 1

    def test_each_citys_months_sum_to_its_candidates(self, data):
        """Every city, with no guard: a city with candidates and no months fails here rather than passing
        silently (#277 review 1, N8)."""
        for city, d in data['cities'].items():
            assert sum(d['candidate_mtime_months'].values()) == d['outcomes'].get('would_fetch', 0), city

    def test_the_eras_partition_the_dated_candidates(self, data):
        """Each era is summed from the months directly, so this is a check and not algebra (review 2, N5)."""
        f = figures(data)
        assert f['dated before 2021-03'] + f['dated 2021-03'] + f['dated from 2021-04'] == f['remaining to try']

    def test_seattle_the_one_host_with_a_16384_default_has_no_candidate(self, data):
        seattle = data['cities']['seattle-wa']
        assert seattle['considered'] > 0 and seattle['outcomes'].get('would_fetch', 0) == 0
        # A candidate can also sit under skipped_ledgered, as pittsburgh-pa's did (review 2, N5).
        assert seattle['outcomes'].get('skipped_ledgered', 0) == 0


    def test_no_kept_file_is_outside_what_the_dry_run_dated(self, data):
        """A kept file is one the dry run saw, unchanged: no month may hold more of them than it counted there."""
        for city, v in data['live'].items():
            if city != LIVE_CITY:           # its files were never opened by the dry run
                dated = data['cities'][city]['candidate_mtime_months']
                assert {m: n for m, n in v['kept_mtime_months'].items() if n > dated.get(m, 0)} == {}, city

    def test_every_stored_date_is_real_and_no_later_than_its_capture(self, data):
        for city, rows in truncated_panos.city_ids().items():
            captured = datetime.date.fromisoformat(data['live'][city]['captured'])
            assert max(datetime.date.fromisoformat(r['stored_mtime']) for r in rows) <= captured, city


def sentences(data):
    """The report's yield sentences, whole: a bare number is satisfied by the same number elsewhere in the text
    (#283 review, N2). Compared with every run of whitespace as one space, so re-wrapping is free."""
    f, live = figures(data), data['live']
    total = data['id_lists_overall']['rows']
    rate = {c: 100.0 * v['outcomes']['recovered'] / v['ids'] for c, v in live.items()}
    low, high = min(rate, key=rate.get), max(rate, key=rate.get)
    dates = {c: v['captured'] for c, v in live.items()}
    assert dates['pittsburgh-pa'] == dates['spgg'] and dates['columbus-oh'] == dates['cdmx']
    return {
        'yield': 'So %d of %d (%s) came back whole, and the other %d (%s) will stay truncated for good.' % (
            f['recovered, all cities'], total, f['recovered %, all cities'], f['stay truncated'],
            f['stay truncated %']),
        'range': 'from %.1f%% in %s to %.1f%% in %s' % (rate[low], low, rate[high], high),
        'lesson 2': "Of the %d, %s were no longer served, or no longer matched, by the time the repair ran "
                    "(%s of pittsburgh-pa's %d)" % (total, f['stay truncated %'], f['live lost %'], f['live total']),
        'crops': 'Crops cut from the %d that stay truncated' % f['stay truncated'],
        'cluster': "why one month holds %d of cdmx's %d" % (f['cdmx 2021-08'], f['cdmx would_fetch']),
        'captured': "pittsburgh-pa's and spgg's on %s, columbus-oh's and cdmx's on %s" % (dates['spgg'],
                                                                                       dates['cdmx']),
    }


def index_sentence(data):
    f, rate = figures(data), sentences(data)['range'][len('from '):]
    return ('recovered %d of the %d (%s; %s); the other %d were retired at Google (%d) or no longer matched what it '
            'serves (%d) and stay truncated' % (
                f['recovered, all cities'], data['id_lists_overall']['rows'], f['recovered %, all cities'], rate,
                f['stay truncated'], f['gone, all cities'], f['mismatch, all cities']))


class TestReportMatchesTheArtifact:
    @pytest.mark.parametrize('name', sorted(sentences(_load())))
    def test_the_sentence_is_in_the_report(self, data, report, name):
        assert sentences(data)[name] in ' '.join(report.split())

    def test_the_index_row_says_the_same(self, data):
        with open(os.path.join(ROOT, 'reports', 'README.md'), encoding='utf8') as f:
            assert index_sentence(data) in f.read()

    @pytest.mark.parametrize('city', sorted(_load()['live']))
    def test_the_yield_table_has_each_citys_row(self, data, report, city):
        """The whole row, so a count cannot be satisfied by the same number elsewhere in the report."""
        v = data['live'][city]
        o = v['outcomes']
        row = '| %s | %d | %d (%.1f%%) | %d | %d |' % (city, v['ids'], o['recovered'],
                                                      100.0 * o['recovered'] / v['ids'], o['gone'], o['mismatch'])
        assert row in report, row

    def test_the_yield_table_has_its_total_row(self, data, report):
        o = {k: sum(v['outcomes'][k] for v in data['live'].values()) for k in truncated_panos.STATUSES}
        n = sum(o.values())
        assert n == data['id_lists_overall']['rows']
        row = '| all four | %d | %d (%.1f%%) | %d | %d |' % (n, o['recovered'], 100.0 * o['recovered'] / n,
                                                            o['gone'], o['mismatch'])
        assert row in report, row

    @pytest.mark.parametrize('name', sorted(figures(_load())))
    def test_the_figure_appears_in_the_report(self, data, report, name):
        assert appears(figures(data)[name], report), '%s = %s is not in the report' % (name, figures(data)[name])

    def test_a_number_inside_a_longer_one_does_not_count(self):
        assert not appears(70, '| spgg | 34707 |') and not appears(70, '70.5') and not appears(70, '1.70')
        assert not appears(277, '(PR #277 at') and not appears(7, '`7e0b4a2`') and not appears(7, '7e0b4a2')
        assert appears(70, '| recovered | 70 |') and appears(70, 'So 70 of 396') and appears(70, 'all 70.')
        assert appears(277, '| gone | 277 |') and appears(7, '7 of the 62 cities')


# The seam figures as the report quotes them, each with the tolerance its rounding allows. A figure is checked
# against the measurement within that tolerance, not by re-rounding, so a decoder bump that moves one reduced
# pixel does not fail the report for nothing (#277 review 2, N1: 16.9543 printed as 16.95 with 0.0007 to spare).
QUOTED = {'whole': ('4.96', 0.02), 'corner': ('32.1', 0.1), 'weakest tile cut': ('16.95', 0.02),
          'neighbour median': ('3.6', 0.1), 'neighbour p95': ('6.4', 0.1), 'neighbour max': ('17.8', 0.1)}
# Integer facts quoted in a phrase, because both are 25 and a bare number would let one mention cover the other
# (review 2, S1).
PHRASES = {'weakest tile': 'at tile %d', 'tile cuts': 'each of the %d interior tile boundaries'}


def sample_seam_figures(tmp_dir):
    """The seam figures the report quotes for samples/sample_pano.jpg (a real 13312x6656 GSV stitch), as floats.
    #277 review 1, S1: two of the three first quoted did not reproduce and none was pinned. Review 2, N6: every
    seam here is common's own code - the file path for whole and corner, _seam_mae_of_luma for each cut - so a
    change to the decode or to SEAM_COLUMNS moves them all together.

    * whole: edge_band_report_from_file on the pano.
    * corner: the top-left 81% of each axis (26 of 32 tiles), saved at quality 90, edge_band_report_from_file.
    * tile cut: _seam_mae_of_luma on the reduced luma cut at each of the 25 interior tile boundaries (every 512
      stored px = 64 reduced columns) - the smallest, and the tile it is at. The luma is decoded as the file
      path decodes it, and asserted to give the same whole-pano seam.
    * neighbours: |column c - column c+1| per column pair of the whole pano - median, 95th percentile, maximum.
      Column pairs by definition, not a seam, so plain numpy.
    """
    common.raise_decompression_bomb_ceiling()
    whole = common.edge_band_report_from_file(SAMPLE_PANO).seam
    corner_path = os.path.join(tmp_dir, 'corner.jpg')
    with Image.open(SAMPLE_PANO) as image:
        image.crop((0, 0, 10816, 5408)).save(corner_path, 'JPEG', quality=90)
    corner = common.edge_band_report_from_file(corner_path).seam
    with Image.open(SAMPLE_PANO) as image:
        image.draft('L', (image.size[0] // common.EDGE_BAND_SCALE, image.size[1] // common.EDGE_BAND_SCALE))
        luma = image.convert('L')
    assert common._seam_mae_of_luma(luma) == whole, 'the cuts must be measured on the decode the sweep makes'
    tile = 512 // common.EDGE_BAND_SCALE
    cuts = {t: common._seam_mae_of_luma(luma.crop((0, 0, t * tile, luma.size[1])))
            for t in range(1, luma.size[0] // tile)}
    weakest = min(cuts, key=cuts.get)
    neighbours = np.abs(np.diff(np.asarray(luma, dtype=float), axis=1)).mean(axis=0)
    return {'whole': whole, 'corner': corner, 'weakest tile cut': cuts[weakest], 'weakest tile': weakest,
            'tile cuts': len(cuts), 'neighbour median': float(np.median(neighbours)),
            'neighbour p95': float(np.percentile(neighbours, 95)), 'neighbour max': float(neighbours.max())}


@pytest.fixture(scope='module')
def seam(tmp_path_factory):
    return sample_seam_figures(str(tmp_path_factory.mktemp('seam')))


@pytest.mark.filterwarnings('ignore::PIL.Image.DecompressionBombWarning')
class TestTheSeamFiguresAreMeasured:

    def test_one_neighbouring_pair_reads_above_the_weakest_cut(self, seam):
        """Why the report says one column pair is noisy: the claim is only true while this holds."""
        assert seam['neighbour max'] > seam['weakest tile cut']

    @pytest.mark.parametrize('name', sorted(QUOTED))
    def test_the_quoted_figure_is_the_measurement(self, seam, report, name):
        quoted, tolerance = QUOTED[name]
        assert appears(quoted, report), '%s: %s is not in the report' % (name, quoted)
        assert abs(seam[name] - float(quoted)) <= tolerance, '%s measures %.4f, quoted %s' % (name, seam[name], quoted)

    @pytest.mark.parametrize('name', sorted(PHRASES))
    def test_the_quoted_count_is_the_measurement(self, seam, report, name):
        phrase = PHRASES[name] % seam[name]
        assert phrase in report, '%s: "%s" is not in the report' % (name, phrase)


# --- The reduction itself, on a hand-written raw directory (the desk-study rule: an artifact the current code
# wrote cannot catch a fault in that code; #277 closing check 2, S4).

DRY_WITH_MONTHS = """Considering 10 panorama(s) from /x/a.worklist.csv
Stored mtimes of the 3 candidate(s): 2020-08-12 to 2021-03-17. Per month:
  2020-08  1
  2021-03  2

Outcomes:
  absent         1
  not_truncated  6
  would_fetch    3
"""
DRY_NONE = """Considering 4 panorama(s) from /x/b.worklist.csv

Outcomes:
  not_truncated  4
"""
DRY_LIVE = """Considering 5 panorama(s) from /x/live.worklist.csv

Outcomes:
  not_truncated  3
  skipped_ledgered 2
"""
TSV = 'a\t3\t2020-08-12 to 2021-03-17\nb\t0\t\nlive\t0\t\nDONE\n'


def _raw(tmp_path, tsv=TSV, a_ids='p1,gone,2020-08-12\np2,recovered,2026-12-30\nshared,mismatch,2021-03-17\n'):
    (tmp_path / 'dry-run').mkdir()
    (tmp_path / 'ids').mkdir()
    for name, text in (('a', DRY_WITH_MONTHS), ('b', DRY_NONE), ('live', DRY_LIVE)):
        (tmp_path / 'dry-run' / ('%s.dry.out' % name)).write_text(text)
    (tmp_path / 'dry-run' / 'fleet_dry.tsv').write_text(tsv)
    head = 'pano_id,status,stored_mtime\n'
    (tmp_path / 'ids' / 'a.truncated.csv').write_text(head + a_ids)
    (tmp_path / 'ids' / 'live.truncated.csv').write_text(head + 'shared,recovered,2026-12-17\nq1,gone,2020-11-02\n')
    return str(tmp_path)


class TestTheReduction:
    def test_a_city_with_months(self, tmp_path):
        raw = _raw(tmp_path)
        got = truncated_panos.parse_dry_run(os.path.join(raw, 'dry-run', 'a.dry.out'))
        assert got['considered'] == 10
        assert got['outcomes'] == {'absent': 1, 'not_truncated': 6, 'would_fetch': 3}
        assert got['candidate_mtime_months'] == {'2020-08': 1, '2021-03': 2}

    def test_a_file_with_no_considering_line_is_refused(self, tmp_path):
        path = tmp_path / 'x.dry.out'
        path.write_text('Outcomes:\n  would_fetch 3\n')
        with pytest.raises(ValueError, match='Considering'):
            truncated_panos.parse_dry_run(str(path))

    CAPTURED = {'a': '2026-12-30', 'live': '2026-12-21'}

    def test_the_whole_reduction(self, tmp_path):
        got = truncated_panos.reduce(_raw(tmp_path), self.CAPTURED)
        assert got['cities']['b'] == {'outcomes': {'not_truncated': 4}, 'candidate_mtime_months': {},
                                      'considered': 4}
        assert got['live'] == {
            'a': {'captured': '2026-12-30', 'ids': 3, 'outcomes': {'recovered': 1, 'gone': 1, 'mismatch': 1},
                  'kept_mtime_months': {'2020-08': 1, '2021-03': 1}},
            'live': {'captured': '2026-12-21', 'ids': 2, 'outcomes': {'recovered': 1, 'gone': 1, 'mismatch': 0},
                     'kept_mtime_months': {'2020-11': 1}}}
        assert got['id_lists_overall'] == {'rows': 5, 'distinct_ids': 4,
                                           'in_more_than_one_list': {'shared': ['a', 'live']}}

    @pytest.mark.parametrize('tsv, why', [
        (TSV.replace('a\t3', 'a\t4'), 'disagrees with the per-city outputs: a'),                  # a count
        (TSV.replace('2021-03-17', '2021-03-18'), 'disagrees with the per-city outputs: a'),      # a range
        (TSV.replace('b\t0\t\n', ''), 'disagrees with the per-city outputs: b'),                  # a city missing
        (TSV.replace('DONE\n', ''), 'does not end in DONE'),                                     # never finished
    ])
    def test_a_fleet_tsv_that_disagrees_is_refused(self, tmp_path, tsv, why):
        with pytest.raises(ValueError, match=why):
            truncated_panos.reduce(_raw(tmp_path, tsv=tsv), self.CAPTURED)

    @pytest.mark.parametrize('row, why', [
        ('p1,,2020-08-12\n', 'not a final one'),             # a capture taken while the city was running
        ('p1,frame_grew,2020-08-12\n', 'not a final one'),
        ('p1,gone,\n', 'no stored date'),
        ('p1,gone,2020-08\n', 'no stored date'),
    ])
    def test_a_row_that_is_not_a_label_of_record_is_refused(self, tmp_path, row, why):
        with pytest.raises(ValueError, match=why):
            truncated_panos.reduce(_raw(tmp_path, a_ids=row), self.CAPTURED)

    def test_a_repeated_id_inside_one_list_is_refused(self, tmp_path):
        raw = _raw(tmp_path, a_ids='p1,gone,2020-08-12\np1,gone,2021-03-01\n')
        with pytest.raises(ValueError, match='repeats'):
            truncated_panos.reduce(raw, self.CAPTURED)
