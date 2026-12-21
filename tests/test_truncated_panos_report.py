"""reports/2026-12-21-truncated-panos-postmortem.md against its committed artifact (#274).

Every number in the report's prose is computed here from reports/data/2026-12-21-truncated-panos.json and must
appear in the markdown (the desk-study rule: a report table is the one place a plausible number has no
compiler). The code-level pins the report cites are elsewhere: TestTheSeamMeasurement in test_black_bands.py,
and the image-phase regression in test_gsv_photometa_zoom.py.
"""

import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT = os.path.join(ROOT, 'reports', '2026-12-21-truncated-panos-postmortem.md')
DATA = os.path.join(ROOT, 'reports', 'data', '2026-12-21-truncated-panos.json')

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

    def test_no_candidate_was_written_after_2021(self, data):
        """#274's acceptance check: a candidate written after the frame checks (2026-09-26) would mean a writer
        path they do not cover. The report's claim is stronger - nothing after 2021-10."""
        months = [m for d in data['cities'].values() for m in d['candidate_mtime_months']]
        assert months and max(months) <= '2021-10'

    def test_each_citys_months_sum_to_its_candidates(self, data):
        for city, d in data['cities'].items():
            if d['candidate_mtime_months']:
                assert sum(d['candidate_mtime_months'].values()) == d['outcomes']['would_fetch'], city


class TestReportMatchesTheArtifact:
    @pytest.mark.parametrize('name', sorted(figures(_load())))
    def test_the_figure_appears_in_the_report(self, data, report, name):
        assert str(figures(data)[name]) in report, '%s = %s is not in the report' % (name, figures(data)[name])
