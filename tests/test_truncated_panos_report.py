"""reports/2026-12-21-truncated-panos-postmortem.md against its committed artifact (#274).

Every number in the report's prose is computed here from reports/data/2026-12-21-truncated-panos.json and must
appear in the markdown (the desk-study rule: a report table is the one place a plausible number has no
compiler). The code-level pins the report cites are elsewhere: TestTheSeamMeasurement in test_black_bands.py,
and the image-phase regression in test_gsv_photometa_zoom.py.
"""

import io
import json
import os
import re

import numpy as np
import pytest
from PIL import Image

from downloaders import common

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
    """`value` occurs in `text` as a whole number, not inside a longer one: '70' must not match inside spgg's
    34707 (#277 review 1, S3; 70 changed to 71 at both quoted places passed every test)."""
    return re.search(r'(?<![\d.])%s(?!\.?\d)' % re.escape(str(value)), text) is not None


def months_before(data, end):
    return sum(n for d in data['cities'].values() for m, n in d['candidate_mtime_months'].items() if m < end)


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
        'dated from 2021-04': remaining - months_before(data, '2021-04'),
        'records absent': sum(d['outcomes'].get('absent', 0) for d in data['cities'].values()),
        'files read': sum(d['considered'] - d['outcomes'].get('absent', 0) for d in data['cities'].values()),
        'cities with no record': sum(1 for d in data['cities'].values() if d['considered'] == 0),
        'still truncated after the live city': remaining + live_total - live['recovered'],
        'seattle-wa considered': data['cities']['seattle-wa']['considered'],
    }
    for city, n in fetch.items():
        if n:
            out['%s considered' % city] = data['cities'][city]['considered']
            out['%s would_fetch' % city] = n
            months = sorted(data['cities'][city]['candidate_mtime_months'])
            out['%s first month' % city], out['%s last month' % city] = months[0], months[-1]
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
        path they do not cover. The report's claim is stronger - nothing after 2021-10 - and it covers only the
        dry-run cities' candidates: pittsburgh-pa's months were not recorded (#277 review 1, S2)."""
        months = [m for d in data['cities'].values() for m in d['candidate_mtime_months']]
        assert months and max(months) <= '2021-10'
        assert data['cities'][LIVE_CITY]['candidate_mtime_months'] == {}

    def test_each_citys_months_sum_to_its_candidates(self, data):
        """Every city, with no guard: a city with candidates and no months fails here rather than passing
        silently (#277 review 1, N8)."""
        for city, d in data['cities'].items():
            assert sum(d['candidate_mtime_months'].values()) == d['outcomes'].get('would_fetch', 0), city

    def test_the_eras_partition_the_dated_candidates(self, data):
        f = figures(data)
        assert f['dated before 2021-03'] + f['dated 2021-03'] + f['dated from 2021-04'] == f['remaining to try']

    def test_seattle_the_one_host_with_a_16384_default_has_no_candidate(self, data):
        seattle = data['cities']['seattle-wa']
        assert seattle['considered'] > 0 and seattle['outcomes'].get('would_fetch', 0) == 0


class TestReportMatchesTheArtifact:
    @pytest.mark.parametrize('name', sorted(figures(_load())))
    def test_the_figure_appears_in_the_report(self, data, report, name):
        assert appears(figures(data)[name], report), '%s = %s is not in the report' % (name, figures(data)[name])

    def test_a_number_inside_a_longer_one_does_not_count(self):
        assert not appears(70, '| spgg | 34707 |') and not appears(70, '70.5') and not appears(70, '1.70')
        assert appears(70, '| recovered | 70 |') and appears(70, 'So 70 of 396') and appears(70, 'all 70.')


def sample_seam_figures():
    """The seam figures the report quotes for samples/sample_pano.jpg (a real 13312x6656 GSV stitch), measured
    through the sweep's own decode (edge_band_report_from_file: luma, draft at 1/8). #277 review 1, S1: two of
    the three first quoted did not reproduce and none was pinned.

    * whole: the pano's own seam.
    * corner: the top-left 81% of each axis (26 of 32 tiles), re-encoded at quality 90, through the file path.
    * tile cut: a full-height cut at each of the 25 interior tile boundaries (every 512 stored px = 64 reduced
      columns), column 0 against the cut's last column - the smallest, and the tile it is at.
    * neighbours: |column c - column c+1| per column pair of the whole pano - median, 95th percentile, maximum.
    """
    common.raise_decompression_bomb_ceiling()
    whole = common.edge_band_report_from_file(SAMPLE_PANO).seam
    with Image.open(SAMPLE_PANO) as image:
        corner_bytes = io.BytesIO()
        image.crop((0, 0, 10816, 5408)).save(corner_bytes, 'JPEG', quality=90)
    corner_path = io.BytesIO(corner_bytes.getvalue())
    with Image.open(corner_path) as image:
        image.draft('L', (image.size[0] // common.EDGE_BAND_SCALE, image.size[1] // common.EDGE_BAND_SCALE))
        corner = common._seam_mae_of_luma(image.convert('L'))
    with Image.open(SAMPLE_PANO) as image:
        image.draft('L', (image.size[0] // common.EDGE_BAND_SCALE, image.size[1] // common.EDGE_BAND_SCALE))
        luma = np.asarray(image.convert('L'), dtype=float)
    tile = 512 // common.EDGE_BAND_SCALE
    cuts = {t: float(np.abs(luma[:, 0] - luma[:, t * tile - 1]).mean()) for t in range(1, luma.shape[1] // tile)}
    weakest = min(cuts, key=cuts.get)
    neighbours = np.abs(np.diff(luma, axis=1)).mean(axis=0)
    return {'whole': '%.2f' % whole, 'corner': '%.1f' % corner,
            'weakest tile cut': '%.2f' % cuts[weakest], 'weakest tile': weakest, 'tile cuts': len(cuts),
            'neighbour median': '%.1f' % np.median(neighbours),
            'neighbour p95': '%.1f' % np.percentile(neighbours, 95),
            'neighbour max': '%.1f' % neighbours.max()}


@pytest.fixture(scope='module')
def seam():
    return sample_seam_figures()


@pytest.mark.filterwarnings('ignore::PIL.Image.DecompressionBombWarning')
class TestTheSeamFiguresAreMeasured:

    def test_the_whole_pano_is_the_sweeps_own_reading(self, seam):
        assert seam['whole'] == '4.96'

    def test_one_neighbouring_pair_reads_above_the_weakest_cut(self, seam):
        """Why the report says one column pair is noisy: the claim is only true while this holds."""
        assert float(seam['neighbour max']) > float(seam['weakest tile cut'])

    @pytest.mark.parametrize('name', ['whole', 'corner', 'weakest tile cut', 'weakest tile', 'tile cuts',
                                      'neighbour median', 'neighbour p95', 'neighbour max'])
    def test_the_figure_appears_in_the_report(self, seam, report, name):
        assert appears(seam[name], report), '%s = %s is not in the report' % (name, seam[name])
