"""Tests for the corpus fetcher.

The fetcher had no tests, and the one behaviour that most needs pinning is *where* it writes:
every study globs `*.csv` over a directory, so a file landing in the wrong one silently changes
the corpus behind committed artifacts rather than failing. .claude/rules/desk-studies.md records this as the reason
Mapillary cities get their own cache directory; the 54-deployment `--all` sweep needs the same
separation, and it pulls richmond-va, a Mapillary deployment, among others.
"""

import io
import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, 'reports', 'scripts'))

import fetch_rawlabels as fr  # noqa: E402


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Redirect both destinations into tmp_path and stub the network."""
    dest = tmp_path / 'rawlabels'
    dest_all = tmp_path / 'rawlabels-all'
    mapillary_dest = tmp_path / 'rawlabels-mapillary'
    monkeypatch.setattr(fr, 'DEST', str(dest))
    monkeypatch.setattr(fr, 'DEST_ALL', str(dest_all))
    # Patched too, or main([]) writes into the developer's real Mapillary cache: the default run
    # fetches both study corpora, and only two of the three destinations were redirected.
    monkeypatch.setattr(fr, 'MAPILLARY_DEST', str(mapillary_dest))

    fetched = []

    def fake_urlopen(request, timeout=None):
        fetched.append(request.full_url)
        return io.BytesIO(b'label_id\n1\n')

    monkeypatch.setattr(fr.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(fr, 'all_cities', lambda: {
        'seattle-wa': 'https://sidewalk-sea.cs.washington.edu',
        'richmond-va': 'https://sidewalk-richmond.cs.washington.edu',
        'crowdstudy': 'https://sidewalk-crowdstudy.cs.washington.edu',
    })
    return dest, dest_all, mapillary_dest, fetched


class TestAllGetsItsOwnDirectory:

    def test_the_two_destinations_are_not_the_same_directory(self):
        """The whole point: an --all sweep must not be able to land in the study corpus."""
        assert fr.DEST != fr.DEST_ALL

    def test_all_writes_outside_the_study_corpus(self, sandbox):
        """--all pulls every deployment, including Mapillary ones. If those land in
        .cache/rawlabels/ then era_replay, click_noise, clamp_census, offaxis_covariate,
        photometa_census and this study all silently analyze 54 cities instead of six."""
        dest, dest_all, _, _ = sandbox
        fr.main(['--all'])
        assert sorted(os.listdir(dest_all)) == ['crowdstudy.csv', 'richmond-va.csv',
                                                'seattle-wa.csv']
        assert not os.path.exists(dest) or os.listdir(dest) == []

    def test_the_study_corpus_fetch_still_writes_to_dest(self, sandbox):
        """The eight-city default is unchanged."""
        dest, dest_all, _, _ = sandbox
        fr.main([])
        got = sorted(os.listdir(dest))
        assert got == sorted(f'{c}.csv' for c in fr.CITIES)
        assert not os.path.exists(dest_all) or os.listdir(dest_all) == []

    def test_a_cached_city_in_one_tree_does_not_satisfy_the_other(self, sandbox):
        """The skip-if-exists check must be per-destination, or an --all sweep would be
        considered already done because the eight-city fetch ran earlier."""
        dest, dest_all, _, fetched = sandbox
        fr.main([])
        fetched.clear()
        fr.main(['--all'])
        assert any('richmond' in u for u in fetched)
        assert any('sidewalk-sea' in u for u in fetched), \
            'seattle was skipped in the --all tree because it existed in the study tree'


class TestFetchDoesNotHangForever:

    def test_the_download_passes_a_timeout(self, tmp_path, monkeypatch):
        """§7 records a deployment that did not respond. With no timeout that is a permanent
        block partway through a multi-gigabyte sweep rather than a logged FAILED line."""
        monkeypatch.setattr(fr, 'DEST', str(tmp_path / 'd'))
        monkeypatch.setattr(fr, 'CITIES', {'x': 'https://example.invalid'})
        # Both study destinations, or main([]) fetches MAPILLARY_CITIES into the developer's real
        # .cache/rawlabels-mapillary/ - where the 11-byte fake below then shadows the real Richmond for
        # ever, since the fetcher skips a file that exists (#165).
        monkeypatch.setattr(fr, 'MAPILLARY_DEST', str(tmp_path / 'm'))
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen['timeout'] = timeout
            return io.BytesIO(b'label_id\n1\n')

        monkeypatch.setattr(fr.urllib.request, 'urlopen', fake_urlopen)
        fr.main([])
        assert seen.get('timeout') is not None, 'the download was issued with no timeout'
        assert seen['timeout'] > 0


class TestTheMapillaryCorpusKeepsItsOwnDirectory:
    """.claude/rules/desk-studies.md's rule, pinned: a Mapillary city in .cache/rawlabels/ silently joins the GSV
    corpus and moves every committed six-city number."""

    def test_the_three_destinations_are_all_distinct(self):
        assert len({fr.DEST, fr.MAPILLARY_DEST, fr.DEST_ALL}) == 3

    def test_the_default_run_separates_the_two_corpora(self, sandbox):
        dest, _, mapillary_dest, _ = sandbox
        fr.main([])
        assert sorted(os.listdir(dest)) == sorted(f'{c}.csv' for c in fr.CITIES)
        assert sorted(os.listdir(mapillary_dest)) == sorted(
            f'{c}.csv' for c in fr.MAPILLARY_CITIES)
        assert not set(os.listdir(dest)) & set(os.listdir(mapillary_dest))

    def test_no_mapillary_city_lands_in_the_gsv_corpus(self, sandbox):
        dest, _, _, _ = sandbox
        fr.main([])
        for city in fr.MAPILLARY_CITIES:
            assert not os.path.exists(os.path.join(dest, f'{city}.csv')), city


class TestEveryCallIsTaggedAsTeamUse:
    """#268: the app's admin API Analytics page counts a /v3/api/ call as ours only when its URL carries
    utm_source=team, and an untagged whole-city rawLabels pull swamps the real outside numbers."""

    def test_every_rawlabels_url_is_tagged(self, sandbox):
        _, _, _, fetched = sandbox
        fr.main([])
        fr.main(['--all'])
        assert fetched
        for url in fetched:
            assert parse_qs(urlsplit(url).query) == {'filetype': ['csv'], 'utm_source': ['team']}, url

    def test_the_roster_url_is_tagged(self, monkeypatch):
        seen = []

        def fake_urlopen(request, timeout=None):
            seen.append(request)
            return io.BytesIO(b'{"cities": []}')

        monkeypatch.setattr(fr.urllib.request, 'urlopen', fake_urlopen)
        fr.all_cities()
        assert [parse_qs(urlsplit(r.full_url).query) for r in seen] == [{'utm_source': ['team']}]
        assert seen[0].get_header('User-agent') == fr.USER_AGENT

    def test_every_rawlabels_call_names_this_script(self, tmp_path, monkeypatch):
        """The app logs each call's User-Agent, which is what says which of our tools made it; urllib's
        default `Python-urllib/3.x` could be anyone's script."""
        monkeypatch.setattr(fr, 'DEST', str(tmp_path / 'd'))
        monkeypatch.setattr(fr, 'MAPILLARY_DEST', str(tmp_path / 'm'))
        agents = []

        def fake_urlopen(request, timeout=None):
            agents.append(request.get_header('User-agent'))
            return io.BytesIO(b'label_id\n1\n')

        monkeypatch.setattr(fr.urllib.request, 'urlopen', fake_urlopen)
        fr.main([])
        assert agents and set(agents) == {fr.USER_AGENT}
        assert 'fetch_rawlabels' in fr.USER_AGENT
