"""The GSV zoom decision from photometa's own image_sizes (#74).

Until #74 the image phase picked a zoom by requesting two tiles (zoom 5 and zoom 3 at x=0, y=0) and asking
which came back non-black. That answers "is there imagery at this zoom?", never "does the frame the app
reported agree with what Google serves?" - so an app frame smaller than Google's top level was fetched at the
top zoom with the app's grid, which is the top-left crop of the pano, saved at the app's exact dimensions with
no black and no undersized tile to give it away.

What replaced it, and what these tests hold:

* **The rule is a consistency check** (choose_zoom): the highest level k whose grid - _dims_at_zoom of the
  app's frame at k - IS a level Google reports. For a native frame it is the probe's answer for every six-level
  shape in OBSERVED_PHOTOMETA, and the native top level for the four- and five-level ones (the probe could only
  say 5 or 3, so a five-level 5376 pano moves from its zoom 3 to zoom 4).
* **A frame no level admits is refused loudly and transiently** by download_single_pano, never cropped - but
  NOT by resolve_frame, which only reports it. resolve_zoom_and_dims, which refetch_panos.py composes with its
  own frame gate, is the probe alone: it never asks photometa and never reads or writes the block latch.
* **On the probe arm, download_single_pano checks the frame too** (frame_covers_pano) - which guards a frame
  SMALLER than Google serves, not a larger one.
* **The probe survives verbatim as the fallback** for every photometa failure and for "not found", so a
  permanent downloaded=0 still rests on the same two black tiles it always did.
* **The image phase shares the depth phase's block latch file, not its pacer.**

Network-free: photometa is stubbed at gsv._fetch_image_levels, the probe at gsv._get_response, tiles at
gsv._download_tiles.
"""

import csv
import io
import logging
import os
import time

import pytest
import requests

from PIL import Image

from downloaders import gsv
from sidewalk_panorama_tools import gsv_tiles
from downloaders.common import DownloadResult, jpeg_dimensions
from test_gsv_stitcher import (OBSERVED_PHOTOMETA, RED, deny_probe, jpeg_bytes, stub_photometa, stub_probe,
                               stub_tiles)

PANO = 'photometaPanoAAAAAAAAA'

SERIES_16384 = [(512, 256), (1024, 512), (2048, 1024), (4096, 2048), (8192, 4096), (16384, 8192)]
SERIES_13312 = [(416, 208), (832, 416), (1664, 832), (3328, 1664), (6656, 3328), (13312, 6656)]
SERIES_3328 = [(416, 208), (832, 416), (1664, 832), (3328, 1664)]            # DC-hist 2007, four levels
SERIES_5376 = [(336, 168), (672, 336), (1344, 672), (2688, 1344), (5376, 2688)]  # Paris-hist, five levels
TWO_LEVELS = [(512, 256), (1024, 512)]

# One encoded tile shared by every stitch, so a 512-tile grid decodes the same small body 512 times.
TILE = jpeg_bytes(RED)


def pano_info(width, height, pano_id=PANO):
    return {'pano_id': pano_id, 'width': width, 'height': height}


def red_tiles(monkeypatch):
    return stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], TILE))


def count_probes(monkeypatch, pick_zoom):
    """stub_probe, keeping the photometa stub the test already installed."""
    fetch = gsv._fetch_image_levels
    requested = stub_probe(monkeypatch, pick_zoom)
    monkeypatch.setattr(gsv, '_fetch_image_levels', fetch)
    return requested


def fresh_latch():
    gsv._write_block_latch(gsv.default_block_latch_path())


# --- the pure rule -----------------------------------------------------------------------------------------

class TestChooseZoomFromReportedLevels:
    @pytest.mark.parametrize('name,sizes', OBSERVED_PHOTOMETA)
    def test_the_native_frame_picks_the_top_level_for_every_observed_pano(self, name, sizes):
        """Reproduces the probe's answer on every real shape - and is not "zoom 5 always": DC-hist has four
        levels and Paris-hist five."""
        assert gsv.choose_zoom(sizes, *sizes[-1]) == (len(sizes) - 1, True), name

    def test_an_app_frame_equal_to_a_lower_level_picks_that_level_not_the_top(self):
        """The max-level shortcut would fetch this 16x8 grid at zoom 5: the top-left quarter of the pano."""
        assert gsv.choose_zoom(SERIES_16384, 8192, 4096) == (4, True)

    def test_a_frame_google_now_serves_larger_is_inconsistent(self):
        """13312 against the 16384 series: no level is the grid the app's frame implies at that level."""
        assert gsv.choose_zoom(SERIES_16384, 13312, 6656) == (5, False)

    def test_a_truncated_series_that_still_agrees_is_a_consistent_fallback(self):
        assert gsv.choose_zoom(SERIES_16384[:4], 16384, 8192) == (3, True)
        assert gsv.choose_zoom(SERIES_16384[:5], 16384, 8192) == (4, True)

    def test_a_height_only_disagreement_is_inconsistent(self):
        """Every other fixture is 2:1 on both sides, so a width-only comparison passed them all - and would
        fetch a frame whose width matches a level with the app's y-grid, silently cutting rows (review 5a)."""
        assert gsv.choose_zoom(SERIES_16384, 16384, 6656) == (5, False)
        assert gsv.choose_zoom(SERIES_16384, 16384, 8192) == (5, True)

    def test_a_frame_from_another_family_is_inconsistent_even_when_smaller_levels_exist(self):
        assert gsv.choose_zoom(SERIES_3328, 16384, 8192) == (3, False)

    def test_it_scans_from_the_top_down(self):
        """Contrived: levels 2 and 4 are both the frame's grid. The higher one is the better image."""
        sizes = [(1, 1), (2, 2), (1024, 512), (3, 3), (4096, 2048)]
        assert gsv.choose_zoom(sizes, 4096, 2048) == (4, True)

    def test_the_series_the_app_frame_belongs_to_is_consistent_at_every_prefix(self):
        """Every level of a real series is itself a consistent fallback for the full frame - the property
        the truncated-series cases above depend on, checked across the whole observed table."""
        for name, sizes in OBSERVED_PHOTOMETA:
            for top in range(len(sizes)):
                assert gsv.choose_zoom(sizes[:top + 1], *sizes[-1]) == (top, True), (name, top)


class TestProbeZoomIsTodaysProbe:
    @pytest.mark.parametrize('pick,expected', [(5, 5), (3, 3), (-1, None)])
    def test_it_answers_what_the_two_tiles_say(self, monkeypatch, pick, expected):
        requested = stub_probe(monkeypatch, pick_zoom=pick)

        assert gsv._probe_zoom(PANO) == expected
        assert requested == ['%s&zoom=3&x=0&y=0&panoid=%s' % (gsv.CBK_BASE_URL, PANO),
                             '%s&zoom=5&x=0&y=0&panoid=%s' % (gsv.CBK_BASE_URL, PANO)]


# --- resolve_frame -----------------------------------------------------------------------------------------

class TestResolveFrameUsesPhotometaFirst:
    def test_reported_levels_pick_the_zoom_and_no_probe_is_sent(self, monkeypatch):
        asked = stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(pano_info(16384, 8192))

        assert frame == gsv.ResolvedFrame(16384, 8192, 5, True, (16384, 8192), 'photometa')
        assert asked == [PANO]

    def test_the_photometa_request_asks_for_no_depth(self, monkeypatch):
        """Through the real _fetch_image_levels, with the api half stubbed: the request must be the 16 KB one,
        and it must ride the photometa session - the one carrying the block-detection hook."""
        captured = {}

        def fake_find(panoid, download_depth=False, locale='en', session=None):
            captured.update(panoid=panoid, download_depth=download_depth, session=session)
            return [None, [[[1], [None, panoid], [None, None, None, [[[[256, 512]], [[512, 1024]]], [512, 512]]]]]]

        api = pytest.importorskip('streetlevel.streetview.api')
        monkeypatch.setattr(api, 'find_panorama_by_id', fake_find)
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(pano_info(1024, 512))

        assert frame == gsv.ResolvedFrame(1024, 512, 1, True, (1024, 512), 'photometa')
        assert captured['download_depth'] is False
        assert isinstance(captured['session'], requests.Session)
        assert gsv._raise_if_blocked in captured['session'].hooks['response']

    @pytest.mark.parametrize('pick,expected', [(5, gsv.ResolvedFrame(1024, 512, 5, True, None, 'probe')),
                                               (-1, None)])
    def test_not_found_falls_through_to_the_probe_before_a_permanent_verdict(self, monkeypatch, pick, expected):
        """D5: photometa's code 2 is not allowed to found a permanent downloaded=0 on its own. The verdict
        rests on the two black tiles, as it always has - GSV's permanent-verdict breaker is 50 (#166), so a
        photometa fault answering "not found" for live panos would still write off 49 a city a night."""
        stub_photometa(monkeypatch, gone=True)
        requested = count_probes(monkeypatch, pick)

        assert gsv.resolve_frame(pano_info(1024, 512)) == expected
        assert len(requested) == 2

    @pytest.mark.parametrize('error', [gsv.DepthPayloadError('unrecognized photometa response'),
                                       requests.ConnectionError('connection reset'),
                                       ValueError('Expecting value: line 1 column 1 (char 0)'),
                                       ImportError('No module named streetlevel'),
                                       KeyError('anything else at all')])
    def test_a_photometa_failure_falls_back_to_the_probe_and_logs_it(self, monkeypatch, caplog, error):
        stub_photometa(monkeypatch, error=error)
        count_probes(monkeypatch, 5)

        with caplog.at_level(logging.WARNING):
            frame = gsv.resolve_frame(pano_info(1024, 512))

        assert frame == gsv.ResolvedFrame(1024, 512, 5, True, None, 'probe')
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any('photometa' in r.getMessage() and PANO in r.getMessage() for r in warnings)
        assert gsv._block_latch_age_hours(gsv.default_block_latch_path()) is None, \
            "only a refusal from Google latches; an ordinary failure says nothing about this host's standing"

    def test_a_non_512_tile_size_is_inconsistent(self, monkeypatch):
        stub_photometa(monkeypatch, SERIES_16384, tile_size=(256, 256))
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(pano_info(16384, 8192))

        assert frame.consistent is False
        assert frame.evidence == 'photometa'
        assert frame.refusal == 'tile_size'
        assert frame.zoom == 5, 'the top level, as reported - not a zoom the stitcher would ever request'

    def test_an_inconsistent_frame_is_reported_not_raised(self, monkeypatch):
        stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        assert gsv.resolve_frame(pano_info(13312, 6656)) == \
            gsv.ResolvedFrame(13312, 6656, 5, False, (16384, 8192), 'photometa', 'frame', tuple(SERIES_16384))


# --- a pano the app reports no frame for (#184) ---------------------------------------------------------------
#
# Before #184, resolve_frame returned None for a record without width/height at zero requests, and
# download_single_pano ledgered that as a PERMANENT downloaded=0 - a write-off without asking Google. All of
# washington-dc's /adminapi/panos records but one lack the dims (78,300 of 78,301, measured 2026-10-06), and
# 1,349 DC panos were written off that way on 2026-09-24/25. Photometa reports the served levels, so the frame
# is taken from Google instead; only the two black probe tiles may still found a permanent verdict.

def dimless(pano_id=PANO, **dims):
    """The record /adminapi/panos serves for a pano with no dims: the keys are omitted (Play's writeNullable)."""
    return dict({'pano_id': pano_id}, **dims)


class TestADimensionlessPanoTakesItsFrameFromPhotometa:
    @pytest.mark.parametrize('record', [dimless(), dimless(width=None, height=None), dimless(height=8192),
                                        dimless(width=16384)],
                             ids=['keys-omitted', 'blank-values', 'width-missing', 'height-missing'])
    def test_the_served_top_level_is_the_frame(self, monkeypatch, record):
        asked = stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(record)

        assert frame == gsv.ResolvedFrame(16384, 8192, 5, True, (16384, 8192), 'photometa-dims')
        assert asked == [PANO], 'one photometa request, and no probe'

    @pytest.mark.parametrize('sizes', [SERIES_3328, SERIES_5376, SERIES_13312])
    def test_every_pyramid_shape_fetches_its_native_top_level(self, monkeypatch, sizes):
        stub_photometa(monkeypatch, sizes)
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(dimless())

        assert (frame.width, frame.height, frame.zoom) == (*sizes[-1], len(sizes) - 1)
        assert frame.consistent is True

    def test_a_non_512_tile_size_is_still_refused(self, monkeypatch):
        stub_photometa(monkeypatch, SERIES_16384, tile_size=(256, 256))
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(dimless())

        assert (frame.consistent, frame.refusal, frame.evidence) == (False, 'tile_size', 'photometa-dims')

    def test_not_found_and_black_probes_is_still_the_permanent_verdict(self, monkeypatch):
        """Seattle's 106 dimensionless records: photometa knew 3 (2026-09-28). The other 103 still end here -
        but now on the same two black 200 tiles every other GSV permanent verdict rests on."""
        asked = stub_photometa(monkeypatch, gone=True)
        probes = count_probes(monkeypatch, -1)

        assert gsv.resolve_frame(dimless()) is None
        assert (len(asked), len(probes)) == (1, 2)

    def test_not_found_but_probe_imagery_is_no_frame_tonight_not_a_disagreement(self, monkeypatch):
        """Imagery at zoom 5 does not say whether the frame is 16384 or 13312 wide, so there is nothing to
        stitch. It is NOT a frame disagreement (#216 review S2): photometa said "not found", which is no answer
        about the frame, and there is no app frame to disagree with or app-side remedy - so it must not count as
        one (#207 alarms on every disagreement). The transient FrameUnknownError, after the probe's two tiles."""
        stub_photometa(monkeypatch, gone=True)
        probes = count_probes(monkeypatch, 5)

        with pytest.raises(gsv.FrameUnknownError) as raised:
            gsv.resolve_frame(dimless())

        assert len(probes) == 2
        assert 'not found' in str(raised.value) and PANO in str(raised.value)
        assert gsv._photometa_run.frames_unknown == 1

    # A pyramid one level short at the bottom: five levels topping out at 16384. Its top is NOT at index
    # _pano_max_zoom(16384) == 5, and the stitcher sizes its grid from the width, so "the top level at zoom
    # len(sizes) - 1" would request a 16x8 grid at zoom 4 - the top-left quarter of the pano, upscaled (#216
    # review S1, the #74 failure mode). choose_zoom says (4, False).
    SHORT_AT_THE_BOTTOM = SERIES_16384[1:]

    def test_a_pyramid_the_stitcher_cannot_fetch_natively_is_refused_at_no_further_request(self, monkeypatch):
        asked = stub_photometa(monkeypatch, self.SHORT_AT_THE_BOTTOM)
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(dimless())

        assert (frame.consistent, frame.refusal, frame.evidence) == (False, 'frame', 'photometa-dims')
        assert asked == [PANO]

    @pytest.mark.parametrize('sizes', [SERIES_16384, SERIES_16384[:4], SERIES_3328, SERIES_5376, SERIES_13312])
    def test_every_consistent_pyramid_is_consistent_through_choose_zoom(self, monkeypatch, sizes):
        """The check is choose_zoom on photometa's own top level, so every observed shape - and a pyramid cut
        short at the TOP, whose top level is still at its own index - passes it."""
        stub_photometa(monkeypatch, sizes)
        deny_probe(monkeypatch)

        frame = gsv.resolve_frame(dimless())

        assert (frame.consistent, frame.zoom) == (True, len(sizes) - 1)

    def test_a_fresh_latch_is_a_transient_raise_at_zero_requests(self, monkeypatch):
        """Not None: a verdict that depended on this host's standing with Google would be a fact about the
        host written into a ledger about panos."""
        fresh_latch()
        asked = stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        with pytest.raises(gsv.FrameUnknownError) as raised:
            gsv.resolve_frame(dimless())

        assert asked == []
        assert PANO in str(raised.value) and 'latch' in str(raised.value)

    @pytest.mark.parametrize('error', [gsv.DepthPayloadError('unrecognized photometa response'),
                                       requests.ConnectionError('connection reset'),
                                       gsv.DepthBlockedError('redirected to https://www.google.com/sorry/')])
    def test_a_photometa_failure_or_refusal_is_a_transient_raise_with_no_probe(self, monkeypatch, error):
        """The probe cannot supply a frame, so it is not sent: one photometa request, then the raise."""
        asked = stub_photometa(monkeypatch, error=error)
        deny_probe(monkeypatch)

        with pytest.raises(gsv.FrameUnknownError):
            gsv.resolve_frame(dimless())

        assert asked == [PANO]

    def test_a_given_up_photometa_is_a_transient_raise_at_zero_requests(self, monkeypatch):
        gsv._photometa_run.given_up = True
        asked = stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        with pytest.raises(gsv.FrameUnknownError):
            gsv.resolve_frame(dimless())
        assert asked == []

    def test_the_transient_is_not_a_frame_disagreement(self):
        """FrameDisagreementError is booked as Google ANSWERING (images-no-success); an unanswered photometa
        is not an answer, so the two must stay apart."""
        assert not issubclass(gsv.FrameUnknownError, gsv.FrameDisagreementError)
        assert gsv.pushback_reason(gsv.FrameUnknownError('x')) is None

    def test_without_photometa_it_is_still_none_at_zero_requests(self, monkeypatch):
        """refetch_panos.py's seam is unchanged: it works from stored files, which always have dims."""
        asked = stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        assert gsv.resolve_frame(dimless(), photometa=False) is None
        assert gsv.resolve_zoom_and_dims(dimless()) is None
        assert asked == []

    def test_the_width_tripwire_sees_the_photometa_width(self, monkeypatch):
        """#121: before #184 a pano with no app dims returned before the tripwire, so it was never checked."""
        seen = []
        monkeypatch.setattr(gsv.common, 'warn_if_wider_than_viewer_ceiling',
                            lambda pano_id, width, source: seen.append((pano_id, width, source)))
        stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        gsv.resolve_frame(dimless())

        assert seen == [(PANO, 16384, 'gsv')]

    def test_one_info_line_names_the_pano_and_the_frame(self, monkeypatch, caplog):
        stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        with caplog.at_level(logging.INFO):
            gsv.resolve_frame(dimless())

        lines = [r.getMessage() for r in caplog.records if 'frame from photometa' in r.getMessage()]
        assert len(lines) == 1 and PANO in lines[0] and '16384x8192' in lines[0]


class TestADimensionlessPanoDownloads:
    def test_it_is_saved_at_googles_frame(self, tmp_path, monkeypatch):
        stub_photometa(monkeypatch, TWO_LEVELS)
        deny_probe(monkeypatch)
        requested = red_tiles(monkeypatch)

        assert gsv.download_single_pano(str(tmp_path), dimless()) == DownloadResult.success
        assert {(x, y) for x, y, _ in requested} == {(0, 0), (1, 0)}
        assert all('&zoom=1&' in url for _x, _y, url in requested)
        assert jpeg_dimensions(str(tmp_path / PANO[:2] / (PANO + '.jpg'))) == (1024, 512)
        assert gsv._photometa_run.frames_from_photometa == 1

    def test_no_frame_is_transient_and_fans_nothing_out(self, tmp_path, monkeypatch, capsys):
        stub_photometa(monkeypatch, gone=True)
        count_probes(monkeypatch, 5)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a pano with no frame must not fan out'))

        with pytest.raises(gsv.FrameUnknownError) as raised:
            gsv.download_single_pano(str(tmp_path), dimless())

        assert not isinstance(raised.value, gsv.FrameDisagreementError)
        assert 'frame disagreement' not in str(raised.value)
        assert 'frame disagreement' not in capsys.readouterr().out
        assert list((tmp_path / PANO[:2]).iterdir()) == []

    def test_an_inconsistent_pyramid_is_a_disagreement_and_fans_nothing_out(self, tmp_path, monkeypatch, capsys):
        """S1 through download_single_pano: refused before the fan-out, never stitched as a quarter."""
        stub_photometa(monkeypatch, SERIES_16384[1:])
        deny_probe(monkeypatch)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('an inconsistent pyramid must not fan out'))

        with pytest.raises(gsv.FrameDisagreementError) as refused:
            gsv.download_single_pano(str(tmp_path), dimless())

        text = str(refused.value)
        assert 'frame disagreement' in text and '16384x8192' in text and 'no width/height' in text
        assert list((tmp_path / PANO[:2]).iterdir()) == []

    def test_a_retired_one_is_the_permanent_verdict(self, tmp_path, monkeypatch):
        stub_photometa(monkeypatch, gone=True)
        count_probes(monkeypatch, -1)
        requested = red_tiles(monkeypatch)

        assert gsv.download_single_pano(str(tmp_path), dimless()) == DownloadResult.failure
        assert requested == []

    def test_an_unanswered_one_raises_and_is_counted(self, tmp_path, monkeypatch):
        fresh_latch()
        stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)

        with pytest.raises(gsv.FrameUnknownError):
            gsv.download_single_pano(str(tmp_path), dimless())
        assert gsv._photometa_run.frames_unknown == 1
        assert gsv._photometa_run.frames_from_photometa == 0


class TestTheImagePhaseSharesTheBlockLatch:
    @pytest.mark.parametrize('error', [gsv.DepthBlockedError('redirected to https://www.google.com/sorry/'),
                                       requests.exceptions.RetryError('too many 429 error responses')])
    def test_a_refusal_writes_the_latch_and_warns_on_both_channels(self, monkeypatch, capsys, caplog, error):
        stub_photometa(monkeypatch, error=error)
        count_probes(monkeypatch, 5)

        with caplog.at_level(logging.ERROR):
            frame = gsv.resolve_frame(pano_info(1024, 512))

        assert frame == gsv.ResolvedFrame(1024, 512, 5, True, None, 'probe')
        age = gsv._block_latch_age_hours(gsv.default_block_latch_path())
        assert age is not None and age < gsv.DEPTH_BLOCK_LATCH_HOURS
        out = capsys.readouterr().out
        assert 'IMAGEDOWNLOAD: WARNING' in out and 'latch' in out
        assert any(r.levelno == logging.ERROR and 'photometa' in r.getMessage() for r in caplog.records)

    def test_a_fresh_latch_means_zero_photometa_requests(self, monkeypatch):
        """Counted, not raised: a stub raising AssertionError is caught by _photometa_levels' own
        `except Exception` and read as a photometa failure, so it could never fail this test (review 5d)."""
        fresh_latch()
        asked = stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)

        assert gsv.resolve_frame(pano_info(1024, 512)) == gsv.ResolvedFrame(1024, 512, 5, True, None, 'probe')
        assert asked == []

    def test_an_expired_latch_is_ignored(self, monkeypatch):
        with open(gsv.default_block_latch_path(), 'w') as f:
            f.write(repr(time.time() - (gsv.DEPTH_BLOCK_LATCH_HOURS + 1) * 3600))
        asked = stub_photometa(monkeypatch, [(512, 256), (1024, 512)])
        deny_probe(monkeypatch)

        assert gsv.resolve_frame(pano_info(1024, 512)).evidence == 'photometa'
        assert asked == [PANO]

    def test_an_explicit_latch_path_is_honoured(self, monkeypatch, tmp_path):
        latch = str(tmp_path / 'elsewhere')
        gsv._write_block_latch(latch)
        asked = stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)

        assert gsv.resolve_frame(pano_info(1024, 512), block_latch_path=latch).evidence == 'probe'
        assert asked == []

    def test_the_warning_is_printed_once_per_run_not_once_per_pano(self, tmp_path, monkeypatch, capsys):
        """No module state: the first refusal writes the latch, and the second pano reads it and never asks."""
        asked = stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        for pano_id in ('refusedPanoOneAAAAAAAA', 'refusedPanoTwoAAAAAAAA'):
            gsv.download_single_pano(str(tmp_path), pano_info(1024, 512, pano_id))

        assert capsys.readouterr().out.count('WARNING - Google refused') == 1
        assert asked == ['refusedPanoOneAAAAAAAA']

    def test_the_depth_phase_then_stands_down(self, tmp_path, monkeypatch, capsys):
        """The point of sharing the FILE: a refusal met in the image phase keeps the depth phase, later in the
        same run, from walking back into the wall."""
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        pytest.importorskip('streetlevel.streetview')

        gsv.resolve_frame(pano_info(1024, 512))
        stop_reasons = {}
        result = gsv._run_depth_phase(str(tmp_path), [{'pano_id': PANO}], stop_reasons=stop_reasons)

        assert result == (0, 0, 0, 0)
        assert stop_reasons['depth_stop'] == gsv.DEPTH_STOP_BLOCKED


class TestResolveZoomAndDimsIsTheProbe:
    """refetch_panos.py's seam keeps its pre-#74 answers (review item 2): the probe alone, no photometa, no
    latch. tests/test_refetch_panos.py::TestRefetchKeepsItsPre74Decisions pins the outcomes through it."""

    def test_it_returns_the_three_tuple_of_a_probe_only_resolve_frame(self, monkeypatch):
        seen = []
        monkeypatch.setattr(gsv, 'resolve_frame', lambda info, **kw: seen.append(kw) or
                            gsv.ResolvedFrame(1, 2, 3, True, None, 'probe'))
        assert gsv.resolve_zoom_and_dims(pano_info(1, 2)) == (1, 2, 3)
        assert seen == [{'photometa': False}]

        monkeypatch.setattr(gsv, 'resolve_frame', lambda info, **kw: None)
        assert gsv.resolve_zoom_and_dims(pano_info(1, 2)) is None

    def test_it_never_asks_photometa(self, monkeypatch):
        """Counted, not raised: _photometa_levels swallows any Exception from the fetch into the fallback,
        so a stub that raised would pass whether or not photometa was asked."""
        asked = stub_photometa(monkeypatch, SERIES_16384)
        count_probes(monkeypatch, 5)

        assert gsv.resolve_zoom_and_dims(pano_info(8192, 4096)) == (8192, 4096, 5)
        assert asked == []

    def test_a_fresh_latch_changes_nothing_here(self, monkeypatch):
        fresh_latch()
        count_probes(monkeypatch, 3)

        assert gsv.resolve_zoom_and_dims(pano_info(5376, 2688)) == (5376, 2688, 3)


# --- the nightly composition -------------------------------------------------------------------------------

# A 16384x8192 frame is past PIL's decompression-bomb pixel count; the stitch is ours, not an upload.
@pytest.mark.filterwarnings('ignore::PIL.Image.DecompressionBombWarning')
class TestDownloadSinglePanoWithReportedLevels:
    def test_a_served_larger_frame_is_refused_not_cropped(self, tmp_path, monkeypatch, capsys, caplog):
        """On master the probe finds zoom 5 and a 26x13 grid is stitched from a 32x16 pano: the top-left 81%,
        saved at 13312x6656 as success. Now it is refused, loudly, and retried next run."""
        stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with caplog.at_level(logging.ERROR):
            with pytest.raises(gsv.FrameDisagreementError) as refused:
                gsv.download_single_pano(str(tmp_path), pano_info(13312, 6656))

        shard = tmp_path / PANO[:2]
        assert list(shard.iterdir()) == []
        out = capsys.readouterr().out
        # scrape.log's line is DownloadRunner's ERROR carrying the exception text (see
        # TestOneErrorLinePerRefusal), so the exception is what must name the pano and both frames.
        for text in (out, str(refused.value)):
            assert PANO in text and '13312x6656' in text and '16384x8192' in text
            assert 'frame disagreement' in text
        assert 'IMAGEDOWNLOAD: WARNING' in out
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    def test_a_lower_matching_level_downloads_the_whole_pano_natively(self, tmp_path, monkeypatch):
        """On master the probe says zoom 5 and this 16x8 grid is requested AT ZOOM 5 - a quarter of the pano."""
        stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)
        requested = red_tiles(monkeypatch)

        assert gsv.download_single_pano(str(tmp_path), pano_info(8192, 4096)) == DownloadResult.success
        assert all('&zoom=4&' in url for _x, _y, url in requested)
        assert {(x, y) for x, y, _ in requested} == {(x, y) for x in range(16) for y in range(8)}

    # (app frame, reported levels, zoom every tile URL must carry, tile grid, outcome) - plan §3.6's
    # consistent rows. The saved frame is always the APP's, never Google's.
    CONSISTENT_ROWS = [
        ((16384, 8192), SERIES_16384, 5, (32, 16), DownloadResult.success),
        ((3328, 1664), SERIES_3328, 3, (7, 4), DownloadResult.success),
        ((5376, 2688), SERIES_5376, 4, (11, 6), DownloadResult.success),
        ((16384, 8192), SERIES_16384[:4], 3, (8, 4), DownloadResult.fallback_success),
        ((16384, 8192), SERIES_16384[:5], 4, (16, 8), DownloadResult.fallback_success),
        ((8192, 4096), SERIES_16384, 4, (16, 8), DownloadResult.success),
    ]

    @pytest.mark.parametrize('frame,sizes,zoom,grid,outcome', CONSISTENT_ROWS)
    def test_every_consistent_case_fetches_that_level_and_saves_the_apps_frame(
            self, tmp_path, monkeypatch, frame, sizes, zoom, grid, outcome):
        stub_photometa(monkeypatch, sizes)
        deny_probe(monkeypatch)
        requested = red_tiles(monkeypatch)

        assert gsv.download_single_pano(str(tmp_path), pano_info(*frame)) == outcome
        assert all('&zoom=%d&' % zoom in url for _x, _y, url in requested)
        assert {(x, y) for x, y, _ in requested} == {(x, y) for x in range(grid[0]) for y in range(grid[1])}
        # Read from the header: a 16384x8192 decode trips PIL's decompression-bomb warning for nothing.
        assert jpeg_dimensions(str(tmp_path / PANO[:2] / (PANO + '.jpg'))) == frame

    def test_fallback_success_is_still_the_upscale_not_the_zoom_number(self, tmp_path, monkeypatch):
        """Zoom 3 is native for a four-level pano and a 4x upscale for a six-level one cut short; zoom 4 is an
        upscale that no "zoom < 5" or "zoom == 3" rule can see. Only the grid-vs-frame test gets all three.

        The stitch itself is stubbed to a thumbnail (the verdict is fetch_pano_image's grid-vs-frame compare,
        which still runs for real); the full-size stitches of these rows are the parametrized test above."""
        red_tiles(monkeypatch)
        monkeypatch.setattr(gsv_tiles, '_stitch_tiles', lambda ok, zoom_dims, final_dims: Image.new('RGB', (8, 4), RED))
        deny_probe(monkeypatch)
        outcomes = {}
        for pano_id, frame, sizes in (('nativeZoom3AAAAAAAAAAA', (3328, 1664), SERIES_3328),
                                      ('cutAtFourAAAAAAAAAAAAA', (16384, 8192), SERIES_16384[:4]),
                                      ('cutAtFiveAAAAAAAAAAAAA', (16384, 8192), SERIES_16384[:5])):
            stub_photometa(monkeypatch, sizes)
            outcomes[pano_id] = gsv.download_single_pano(str(tmp_path), pano_info(*frame, pano_id=pano_id))

        assert outcomes == {'nativeZoom3AAAAAAAAAAA': DownloadResult.success,
                            'cutAtFourAAAAAAAAAAAAA': DownloadResult.fallback_success,
                            'cutAtFiveAAAAAAAAAAAAA': DownloadResult.fallback_success}

    def test_a_gone_pano_is_still_the_permanent_failure_verdict(self, tmp_path, monkeypatch):
        stub_photometa(monkeypatch, gone=True)
        count_probes(monkeypatch, -1)
        requested = red_tiles(monkeypatch)

        assert gsv.download_single_pano(str(tmp_path), pano_info(1024, 512)) == DownloadResult.failure
        assert requested == []

    def test_a_disagreement_is_transient_not_a_verdict(self, tmp_path, monkeypatch):
        """Raised, so DownloadRunner counts it in tonight's failures and does NOT ledger it - the app's record
        is what is wrong (#217) and a gsv_data refresh corrects it, and permanence with no GSV breaker is the
        wrong default for a new evidence source."""
        stub_photometa(monkeypatch, SERIES_3328)
        deny_probe(monkeypatch)

        with pytest.raises(gsv.FrameDisagreementError):
            gsv.download_single_pano(str(tmp_path), pano_info(16384, 8192))
        assert not issubclass(gsv.FrameDisagreementError, (OSError, ValueError))


class TestRequestsPerPano:
    """Plan §3.5, asserted: (photometa, probe, tile) requests per pano."""

    def run(self, tmp_path, monkeypatch, *, sizes=None, gone=False, pick=5, frame=(1024, 512), pano_id=PANO):
        asked = stub_photometa(monkeypatch, sizes, gone=gone)
        probes = count_probes(monkeypatch, pick)
        tiles = red_tiles(monkeypatch)
        gsv.download_single_pano(str(tmp_path), pano_info(*frame, pano_id=pano_id))
        return len(asked), len(probes), len(tiles)

    def test_a_new_live_pano_costs_one_photometa_and_no_probe(self, tmp_path, monkeypatch):
        assert self.run(tmp_path, monkeypatch, sizes=[(512, 256), (1024, 512)]) == (1, 0, 2)

    def test_a_retired_pano_costs_one_photometa_and_two_probes(self, tmp_path, monkeypatch):
        assert self.run(tmp_path, monkeypatch, gone=True, pick=-1) == (1, 2, 0)

    def test_a_latched_run_costs_five_probes_and_no_photometa(self, tmp_path, monkeypatch):
        """Two to pick the zoom and three for the probe arm's frame check (frame_covers_pano): two tiles past
        the grid, and since #181 the last in-grid tile on the middle row."""
        fresh_latch()
        assert self.run(tmp_path, monkeypatch, sizes=[(512, 256), (1024, 512)], pick=5) == (0, 5, 2)

    def test_a_photometa_failure_costs_one_photometa_and_five_probes(self, tmp_path, monkeypatch):
        asked = stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))
        probes = count_probes(monkeypatch, 5)
        tiles = red_tiles(monkeypatch)
        gsv.download_single_pano(str(tmp_path), pano_info(1024, 512))
        assert (len(asked), len(probes), len(tiles)) == (1, 5, 2)

    def test_a_not_found_costs_one_photometa_and_five_probes(self, tmp_path, monkeypatch):
        """Photometa's "not found" on a pano the probe still finds imagery for - the third probe-arm route."""
        assert self.run(tmp_path, monkeypatch, gone=True, pick=5) == (1, 5, 2)

    def test_a_pano_already_on_disk_costs_nothing(self, tmp_path, monkeypatch):
        shard = tmp_path / PANO[:2]
        shard.mkdir()
        (shard / (PANO + '.jpg')).write_bytes(b'already here')
        assert self.run(tmp_path, monkeypatch, sizes=[(512, 256), (1024, 512)]) == (0, 0, 0)

    # #185 Part 2: a pano Google serves larger than the app's frame (tests/test_gsv_served_larger.py's fixture, a
    # small analogue of 13312 on 16384). Kept, it costs exactly one native fan-out at Google's frame; refused (the
    # shipped default), exactly what it cost on master; rebuilt from an original on disk, nothing.

    def run_served_larger(self, tmp_path, monkeypatch):
        from test_gsv_served_larger import APP, PANO as KEPT_PANO, SERVED
        asked = stub_photometa(monkeypatch, SERVED)
        probes = count_probes(monkeypatch, 5)
        tiles = red_tiles(monkeypatch)
        try:
            gsv.download_single_pano(str(tmp_path), pano_info(*APP, pano_id=KEPT_PANO))
        except gsv.FrameDisagreementError:
            pass
        return len(asked), len(probes), len(tiles)

    def test_a_pano_served_larger_costs_one_photometa_and_one_native_fan_out_when_kept(self, tmp_path,
                                                                                        monkeypatch):
        monkeypatch.setattr(gsv, 'KEEP_SERVED_LARGER_ORIGINALS', True)
        assert self.run_served_larger(tmp_path, monkeypatch) == (1, 0, 8)

    def test_a_pano_served_larger_costs_one_photometa_and_no_tile_when_refused(self, tmp_path, monkeypatch):
        assert self.run_served_larger(tmp_path, monkeypatch) == (1, 0, 0)

    def test_a_copy_rebuilt_from_a_kept_original_costs_nothing(self, tmp_path, monkeypatch):
        from test_gsv_served_larger import PANO as KEPT_PANO, place_native
        monkeypatch.setattr(gsv, 'KEEP_SERVED_LARGER_ORIGINALS', True)
        place_native(tmp_path)
        assert self.run_served_larger(tmp_path, monkeypatch) == (0, 0, 0)
        assert os.path.isfile(os.path.join(str(tmp_path), KEPT_PANO[:2], KEPT_PANO + '.jpg'))

    def test_a_photosphere_costs_one_photo_host_request_and_no_photometa_probe_or_tile(self, tmp_path,
                                                                                         monkeypatch):
        """#223: a CAoS id is fetched whole from the photo host; cbk has no tiles for it."""
        from test_gsv_photosphere import AF1Q_PANO, FRAME, serve, stub_photo_host
        host = stub_photo_host(monkeypatch, serve())
        assert self.run(tmp_path, monkeypatch, sizes=TWO_LEVELS, frame=FRAME, pano_id=AF1Q_PANO) == (0, 0, 0)
        assert len(host.requests) == 1

    # #184: a pano the app reports no frame for. The extra cost over a dimensioned pano is one photometa request
    # when photometa answers, and nothing when it cannot be asked - the probe is never a substitute for a frame.

    def run_dimless(self, tmp_path, monkeypatch, **photometa):
        asked = stub_photometa(monkeypatch, **photometa)
        probes = count_probes(monkeypatch, 5)
        tiles = red_tiles(monkeypatch)
        try:
            gsv.download_single_pano(str(tmp_path), dimless())
        except (gsv.FrameUnknownError, gsv.FrameDisagreementError):
            pass
        return len(asked), len(probes), len(tiles)

    def test_a_new_dimensionless_live_pano_costs_one_photometa_and_no_probe(self, tmp_path, monkeypatch):
        assert self.run_dimless(tmp_path, monkeypatch, sizes=TWO_LEVELS) == (1, 0, 2)

    def test_a_new_dimensionless_retired_pano_costs_one_photometa_and_two_probes(self, tmp_path, monkeypatch):
        asked = stub_photometa(monkeypatch, gone=True)
        probes = count_probes(monkeypatch, -1)
        tiles = red_tiles(monkeypatch)
        assert gsv.download_single_pano(str(tmp_path), dimless()) == DownloadResult.failure
        assert (len(asked), len(probes), len(tiles)) == (1, 2, 0)

    def test_a_dimensionless_pano_photometa_does_not_know_but_the_probe_sees_costs_three(self, tmp_path,
                                                                                         monkeypatch):
        asked = stub_photometa(monkeypatch, gone=True)
        probes = count_probes(monkeypatch, 5)
        tiles = red_tiles(monkeypatch)
        with pytest.raises(gsv.FrameUnknownError):
            gsv.download_single_pano(str(tmp_path), dimless())
        assert (len(asked), len(probes), len(tiles)) == (1, 2, 0)

    def test_a_dimensionless_pano_with_an_inconsistent_pyramid_costs_one_photometa(self, tmp_path, monkeypatch):
        assert self.run_dimless(tmp_path, monkeypatch, sizes=SERIES_16384[1:]) == (1, 0, 0)

    def test_a_dimensionless_pano_under_a_fresh_latch_costs_nothing(self, tmp_path, monkeypatch):
        fresh_latch()
        assert self.run_dimless(tmp_path, monkeypatch, sizes=TWO_LEVELS) == (0, 0, 0)

    def test_a_dimensionless_pano_whose_photometa_fails_costs_one_photometa_and_no_probe(self, tmp_path,
                                                                                         monkeypatch):
        assert self.run_dimless(tmp_path, monkeypatch, error=gsv.DepthPayloadError('down')) == (1, 0, 0)


# --- the probe arm checks the frame too (review item 1) ------------------------------------------------------

def url_xy(url):
    """(x, y) of a cbk tile URL."""
    query = dict(part.split('=', 1) for part in url.split('?', 1)[1].split('&'))
    return int(query['x']), int(query['y'])


def ledger_ids(storage_path):
    """pano_id_log.csv's (pano_id, downloaded) pairs, header and fetch stamp dropped; [] when absent."""
    path = os.path.join(str(storage_path), 'pano_id_log.csv')
    if not os.path.exists(path):
        return []
    with open(path, newline='') as f:
        return [row[:2] for row in csv.reader(f) if row and row[0] != 'pano_id']

def serve_pyramid(monkeypatch, sizes):
    """A CBK stand-in for a pano Google serves as `sizes`: a tile is imagery iff it lies inside the level at its
    zoom, black otherwise - Google's answer for an out-of-range tile. The probe's tiles and frame_covers_pano's
    both go through _get_response, so this is the whole of CBK the probe arm can see. Returns the URLs asked."""
    requested = []
    black, grey = jpeg_bytes((0, 0, 0), (16, 16)), jpeg_bytes((90, 90, 90), (16, 16))

    def fake_get_response(url, session, stream=False):
        requested.append(url)
        query = dict(part.split('=', 1) for part in url.split('?', 1)[1].split('&'))
        zoom, x, y = int(query['zoom']), int(query['x']), int(query['y'])
        inside = zoom < len(sizes) and x * gsv.TILE_SIZE < sizes[zoom][0] and y * gsv.TILE_SIZE < sizes[zoom][1]
        return io.BytesIO(grey if inside else black)

    monkeypatch.setattr(gsv_tiles, '_get_response', fake_get_response)
    return requested


@pytest.mark.filterwarnings('ignore::PIL.Image.DecompressionBombWarning')
class TestTheProbeArmChecksTheFrame:
    """The probe answers "is there imagery at zoom 5 or 3 at (0, 0)?", which a crop passes. Before the review
    fix an 8192x4096 app frame on a pano Google serves at 16384 was stitched as the top-left quarter and
    ledgered downloaded=1 on any night photometa did not answer - so a photometa refusal was only a delay."""

    @pytest.mark.parametrize('frame', [(8192, 4096), (13312, 6656)])
    @pytest.mark.parametrize('why', ['failure', 'latch', 'not_found'])
    def test_a_frame_smaller_than_google_serves_is_refused_and_saves_nothing(
            self, tmp_path, monkeypatch, capsys, frame, why):
        if why == 'latch':
            fresh_latch()
        stub_photometa(monkeypatch, SERIES_16384, gone=(why == 'not_found'),
                       error=gsv.DepthPayloadError('photometa down') if why == 'failure' else None)
        requested = serve_pyramid(monkeypatch, SERIES_16384)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with pytest.raises(gsv.FrameDisagreementError) as refused:
            gsv.download_single_pano(str(tmp_path), pano_info(*frame))

        assert list((tmp_path / PANO[:2]).iterdir()) == []
        assert len(requested) == 3, 'two probe tiles, then the first tile past the grid - never the fan-out'
        assert 'frame disagreement' in str(refused.value) and 'tile probe' in str(refused.value)
        assert 'larger' in str(refused.value)
        assert 'frame disagreement' in capsys.readouterr().out

    @pytest.mark.parametrize('why', ['failure', 'latch', 'not_found'])
    def test_a_frame_larger_than_google_serves_is_refused_and_saves_nothing(self, tmp_path, monkeypatch, capsys,
                                                                            why):
        """#181 Part 1, the residual #156's D4 left open: an app frame of 16384x8192 on a pano Google serves at
        13312x6656. Nothing past a 32x16 grid has imagery, so the two past-the-grid tiles pass it; before #181
        it stitched ~34% black (under STITCH_MAX_BLACK_FRACTION) and was saved and ledgered downloaded=1. The
        photometa arm refused it; now the probe arm does too, on all three routes onto that arm."""
        if why == 'latch':
            fresh_latch()
        stub_photometa(monkeypatch, SERIES_13312, gone=(why == 'not_found'),
                       error=gsv.DepthPayloadError('photometa down') if why == 'failure' else None)
        requested = serve_pyramid(monkeypatch, SERIES_13312)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with pytest.raises(gsv.FrameDisagreementError) as refused:
            gsv.download_single_pano(str(tmp_path), pano_info(16384, 8192))

        assert list((tmp_path / PANO[:2]).iterdir()) == []
        assert [url_xy(url) for url in requested] == [(0, 0), (0, 0), (32, 8), (0, 16), (31, 8)], \
            'the probe, the two tiles past the grid, then the last in-grid tile - never the fan-out'
        message = str(refused.value)
        assert PANO in message and 'frame disagreement' in message and 'tile probe' in message
        assert 'smaller' in message and '16384x8192' in message
        out = capsys.readouterr().out
        assert 'frame disagreement' in out and 'retried next run' in out

    def test_a_frame_larger_than_served_is_counted_and_not_ledgered(self, tmp_path, monkeypatch, caplog):
        """The same refusal through the image phase: no pano_id_log.csv row (so it is asked again next run),
        no JPEG, one ERROR naming it - the shape of every other FrameDisagreementError."""
        import DownloadRunner
        stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))
        serve_pyramid(monkeypatch, SERIES_13312)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with caplog.at_level(logging.WARNING):
            DownloadRunner.download_panorama_images(str(tmp_path), [dict(pano_info(16384, 8192), source='gsv')])

        assert ledger_ids(tmp_path) == []
        assert list(tmp_path.rglob('*.jpg')) == []
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1 and 'frame disagreement' in errors[0] and PANO in errors[0]

    @pytest.mark.parametrize('why', ['photometa', 'failure', 'latch', 'not_found'])
    def test_a_13312_frame_of_a_16384_pano_through_the_image_phase_leaves_no_corner_on_the_store(
            self, tmp_path, monkeypatch, caplog, why):
        """The #274 regression, end to end: a 13312x6656 frame for a pano Google serves at 16384x8192, driven
        through the image phase on the photometa arm and all three routes onto the probe arm.

        In 2020-21 that frame did not come from a record: it was the downloader's own default for every host
        but Seattle's (hardcoded from 2021-03-19, 887f926, until 2022-03-22, f5638ec; before that, the size in
        Google's cbk XML metadata or the same default when that read failed). Stitched at it, the top-left
        26x13 tiles were saved as a whole, valid JPEG and ledgered downloaded=1 - 9,803 files in four cities
        (reports/2026-12-21-truncated-panos-postmortem.md). Today the frame enters through the /adminapi/panos
        record, so that is where the test feeds it; the refusal compares the frame with what Google serves,
        so it holds whatever the frame's source. The invariant: no JPEG at all, no ledger row (so it is asked
        again), one ERROR naming the pano, no fan-out - and the ERROR names the arm that refused, so the latch
        arm cannot pass by quietly asking photometa (#277 review 1, N8)."""
        import DownloadRunner
        if why == 'latch':
            fresh_latch()
        if why == 'photometa':
            stub_photometa(monkeypatch, SERIES_16384)
            deny_probe(monkeypatch)
        else:
            stub_photometa(monkeypatch, SERIES_16384, gone=(why == 'not_found'),
                           error=gsv.DepthPayloadError('photometa down') if why == 'failure' else None)
            serve_pyramid(monkeypatch, SERIES_16384)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with caplog.at_level(logging.WARNING):
            DownloadRunner.download_panorama_images(str(tmp_path), [dict(pano_info(13312, 6656), source='gsv')])

        assert list(tmp_path.rglob('*.jpg')) == [], 'the corner must never reach the store'
        assert ledger_ids(tmp_path) == []
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1 and 'frame disagreement' in errors[0] and PANO in errors[0]
        assert ('tile probe' in errors[0]) == (why != 'photometa'), errors[0]

    @pytest.mark.parametrize('why', ['failure', 'latch', 'not_found'])
    def test_a_retired_pano_is_the_permanent_verdict_not_a_frame_refusal(self, tmp_path, monkeypatch, why):
        """The order #181's check depends on. CBK answers a retired pano with a black 200 at every tile, which
        frame_covers_pano now reads as a refusal (a frame larger than served). If the check ran before the
        probe's verdict, every retired pano - ~52% of labelled ones - would become a nightly retried frame
        disagreement instead of one permanent downloaded=0. The probe's two black tiles answer first, the pano
        is ledgered 0, and the frame check is never asked."""
        import DownloadRunner
        if why == 'latch':
            fresh_latch()
        stub_photometa(monkeypatch, gone=(why == 'not_found'),
                       error=gsv.DepthPayloadError('photometa down') if why == 'failure' else None)
        requested = serve_pyramid(monkeypatch, [])               # retired: black at every zoom and tile
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a retired pano must not fan out'))

        DownloadRunner.download_panorama_images(str(tmp_path), [dict(pano_info(16384, 8192), source='gsv')])

        assert ledger_ids(tmp_path) == [[PANO, '0']]
        assert [url_xy(url) for url in requested] == [(0, 0), (0, 0)], 'the probe only - no frame check'

    @pytest.mark.parametrize('frame,sizes,outcome', [((16384, 8192), SERIES_16384, DownloadResult.success),
                                                      ((3328, 1664), SERIES_3328, DownloadResult.success)])
    def test_a_frame_that_is_what_google_serves_stitches_as_before(self, tmp_path, monkeypatch, frame, sizes,
                                                                    outcome):
        stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))
        requested = serve_pyramid(monkeypatch, sizes)
        tiles = red_tiles(monkeypatch)

        assert gsv.download_single_pano(str(tmp_path), pano_info(*frame)) == outcome
        assert len(requested) == 5, 'two probe tiles, two past the grid, one in it (#181) - then the fan-out'
        assert jpeg_dimensions(str(tmp_path / PANO[:2] / (PANO + '.jpg'))) == frame
        assert tiles, 'the fan-out ran'

    def test_the_check_asks_at_the_zoom_the_probe_chose(self, tmp_path, monkeypatch):
        """Round two: a check hard-coded to zoom 5 survived every test above, since each one that reaches it at
        zoom 3 has a frame that passes - and it would switch the check off for every zoom-3 fallback. A
        four-level pano (3328 top) whose app frame is its zoom-2 level, 1664x832: the probe finds zoom 5 black
        and zoom 3 live, so the fan-out would be a 4x2 grid at zoom 3, the top-left quarter of a 7x4 level. At
        zoom 5 the check finds nothing past any grid and passes it."""
        stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))
        requested = serve_pyramid(monkeypatch, SERIES_3328)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with pytest.raises(gsv.FrameDisagreementError):
            gsv.download_single_pano(str(tmp_path), pano_info(1664, 832))
        assert requested[2:] and all('zoom=3' in url for url in requested[2:])

    def test_the_check_is_not_spent_when_photometa_answered(self, tmp_path, monkeypatch):
        stub_photometa(monkeypatch, SERIES_16384)
        monkeypatch.setattr(gsv, 'frame_covers_pano', lambda *a: pytest.fail('photometa already decided'))
        deny_probe(monkeypatch)
        red_tiles(monkeypatch)

        assert gsv.download_single_pano(str(tmp_path), pano_info(16384, 8192)) == DownloadResult.success


class TestTheRefusalNamesItsReason:
    def test_a_non_512_tile_refusal_says_tiles_not_levels(self, tmp_path, monkeypatch):
        """The reviewers' repro read "no reported level admits it" over two identical frames (NIT)."""
        stub_photometa(monkeypatch, SERIES_16384, tile_size=(256, 256))
        deny_probe(monkeypatch)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with pytest.raises(gsv.FrameDisagreementError) as refused:
            gsv.download_single_pano(str(tmp_path), pano_info(16384, 8192))

        assert 'frame disagreement' in str(refused.value)
        assert 'tiles that are not 512 px' in str(refused.value)
        assert 'no reported level' not in str(refused.value)


class TestOneErrorLinePerRefusal:
    def test_the_runner_logs_one_error_naming_the_disagreement(self, tmp_path, monkeypatch, caplog):
        """scrape.log carries one ERROR per refused pano - DownloadRunner's, with the exception text - so
        `grep "frame disagreement" scrape.log` counts refusals."""
        import DownloadRunner
        stub_photometa(monkeypatch, SERIES_16384)
        deny_probe(monkeypatch)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('a refused frame must not fan out'))

        with caplog.at_level(logging.WARNING):
            DownloadRunner.download_panorama_images(
                str(tmp_path), [dict(pano_info(13312, 6656), source='gsv')])

        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert 'frame disagreement' in errors[0] and PANO in errors[0]


# --- per-run memory, the once-per-run line, and the host state (review items 4, 6, 7, 10) --------------------

def stub_photometa_answers(monkeypatch, answers):
    """_fetch_image_levels answering from a script, one entry per call: an Exception is raised, anything else
    is a sizes list answered as 512 px levels. Returns the pano ids asked, in order."""
    asked = []
    script = list(answers)

    def fake_fetch_image_levels(pano_id, session):
        asked.append(pano_id)
        answer = script.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return gsv.ImageLevels([tuple(size) for size in answer], (512, 512))

    monkeypatch.setattr(gsv, '_fetch_image_levels', fake_fetch_image_levels)
    return asked


def download_all(tmp_path, count, prefix):
    for i in range(count):
        pano_id = ('%s%02d' % (prefix, i)).ljust(22, 'A')
        gsv.download_single_pano(str(tmp_path), pano_info(1024, 512, pano_id))



class TestPhotometaFailuresAreRememberedForTheRun:
    """Review item 4: a photometa fault that is not a refusal used to cost every new pano the whole retry
    policy (~3.5 minutes at the production timeout) with nothing on stdout."""

    def test_five_panos_against_a_failing_photometa_make_three_photometa_calls(self, tmp_path, monkeypatch,
                                                                              capsys, caplog):
        asked = stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        with caplog.at_level(logging.WARNING):
            download_all(tmp_path, 5, 'failingPano')

        assert len(asked) == gsv.PHOTOMETA_MAX_CONSECUTIVE_FAILURES == 3
        out = capsys.readouterr().out
        assert out.count('photometa did not answer') == 1, 'named once per run, not once per pano'
        assert sum('photometa did not answer' in r.getMessage() for r in caplog.records) == 1
        assert len(list(tmp_path.rglob('*.jpg'))) == 5, 'every pano still downloads, from the probe'
        assert gsv._block_latch_age_hours(gsv.default_block_latch_path()) is None

    def test_only_consecutive_failures_count(self, tmp_path, monkeypatch):
        down = gsv.DepthPayloadError('photometa down')
        asked = stub_photometa_answers(monkeypatch, [down, down, TWO_LEVELS, down, down, TWO_LEVELS])
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 6, 'flakyPano')

        assert len(asked) == 6

    def test_a_not_found_is_an_answer_and_resets_the_count(self, tmp_path, monkeypatch):
        """Round two: "only a levels answer resets the count" survived. Code 2 is photometa answering, so fail,
        fail, not-found, fail, fail leaves the count at 2 and the sixth pano still asks."""
        asked = []
        script = ['fail', 'fail', 'gone', 'fail', 'fail', 'levels']

        def fake_fetch_image_levels(pano_id, session):
            asked.append(pano_id)
            answer = script.pop(0)
            if answer == 'fail':
                raise gsv.DepthPayloadError('photometa down')
            return None if answer == 'gone' else gsv.ImageLevels([tuple(size) for size in TWO_LEVELS], (512, 512))

        monkeypatch.setattr(gsv, '_fetch_image_levels', fake_fetch_image_levels)
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 6, 'goneResetsPano')

        assert len(asked) == 6

    def test_a_refusal_after_failures_still_latches_and_warns(self, tmp_path, monkeypatch, capsys):
        down = gsv.DepthPayloadError('photometa down')
        asked = stub_photometa_answers(monkeypatch, [down, down, gsv.DepthBlockedError('HTTP 403')])
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 4, 'refusedLatePano')

        assert len(asked) == 3
        age = gsv._block_latch_age_hours(gsv.default_block_latch_path())
        assert age is not None and age < gsv.DEPTH_BLOCK_LATCH_HOURS
        out = capsys.readouterr().out
        assert out.count('WARNING - Google refused') == 1

    def test_a_refusal_with_an_unwritable_latch_is_still_remembered_for_the_run(self, tmp_path, monkeypatch):
        """Round two F1: the latch file is the cross-process record of a refusal, but _write_block_latch never
        raises - a --depth-block-latch in a missing directory, or a full temp dir, leaves no file. The run must
        still stop asking a host that just refused it, or every new pano pays the refusal's retry back-off."""
        monkeypatch.setattr(gsv, 'image_block_latch_path', str(tmp_path / 'no-such-dir' / 'latch'))
        asked = stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 4, 'unlatchablePano')

        assert gsv._block_latch_age_hours(gsv.image_block_latch_path) is None, 'the latch really was unwritable'
        assert len(asked) == 1, 'a refused host was asked %d times in one run' % len(asked)
        assert len(list(tmp_path.rglob('*.jpg'))) == 4, 'every pano still downloads, from the probe'

    def test_both_channels_give_the_latch_the_same_reach(self, tmp_path, monkeypatch, capsys, caplog):
        """Round two: stdout said "next 6 hours, on every city" while scrape.log said "the rest of this run"."""
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)

        with caplog.at_level(logging.WARNING):
            gsv.resolve_frame(pano_info(1024, 512))

        logged = [r.getMessage() for r in caplog.records if 'Google refused' in r.getMessage()]
        reach = 'next %g hours, on every city this host runs' % gsv.DEPTH_BLOCK_LATCH_HOURS
        assert len(logged) == 1 and reach in logged[0] and 'rest of this run' not in logged[0]
        assert reach in capsys.readouterr().out

    def test_a_refusal_is_the_runs_only_fallback_line(self, tmp_path, monkeypatch, capsys):
        """The refusal WARNING already says the probe answers from here on; the latched panos after it must
        not add the latch line on top."""
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 3, 'refusedFirstPano')

        narrative = [line for line in capsys.readouterr().out.splitlines()
                     if line.startswith('IMAGEDOWNLOAD: ')]
        assert len(narrative) == 1 and 'Google refused' in narrative[0]


class TestAFreshLatchSaysSoOnStdout:
    """Review item 10: under a fresh latch the image phase ran on the probe with nothing on stdout."""

    def test_one_line_per_run_naming_the_latch_and_its_reach(self, tmp_path, monkeypatch, capsys, caplog):
        fresh_latch()
        stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        with caplog.at_level(logging.WARNING):
            download_all(tmp_path, 3, 'latchedPano')

        lines = [line for line in capsys.readouterr().out.splitlines() if 'block latch' in line]
        assert len(lines) == 1
        assert 'hours' in lines[0] and 'every city' in lines[0]
        assert sum('block latch' in r.getMessage() for r in caplog.records) == 1


class TestARefusalForfeitsTheEarnedDepthPace:
    """Review item 7, shipped default D6: an image-phase refusal forfeits the depth pacer's earned standing,
    exactly as a depth-phase refusal does - the latch expires after 6 hours, the earned pace after 24."""

    @pytest.fixture
    def earned(self, monkeypatch):
        monkeypatch.setattr(gsv, 'depth_start_interval', 1.0)
        monkeypatch.setattr(gsv, 'depth_min_request_interval', 0.25)
        gsv._write_pace_state(gsv.default_pace_state_path(), 0.25, 150)
        assert gsv._load_pace_state(gsv.default_pace_state_path()) == (0.25, 150)

    def test_a_refusal_resets_it_to_the_opening_interval(self, monkeypatch, earned):
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)

        gsv.resolve_frame(pano_info(1024, 512))

        assert gsv._load_pace_state(gsv.default_pace_state_path()) == (1.0, 0)
        assert gsv.DepthPacer(state_path=gsv.default_pace_state_path()).interval == 1.0

    def test_an_ordinary_failure_leaves_it_alone(self, monkeypatch, earned):
        stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))
        count_probes(monkeypatch, 5)

        gsv.resolve_frame(pano_info(1024, 512))

        assert gsv._load_pace_state(gsv.default_pace_state_path()) == (0.25, 150)


class TestTheFlagsMoveTheImagePhasesHostStateToo:
    """Review item 6: with --depth-block-latch set, the image phase used to read and write the DEFAULT latch
    while the depth phase read the flagged one - so an image-phase refusal promised a stand-down on stdout
    and the depth phase then sent its requests anyway."""

    def call_main(self, tmp_path, monkeypatch, *flags):
        import DownloadRunner
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text('pano_id,width,height,lat,lng,camera_heading,camera_pitch,source,has_labels\n'
                            '%s,1024,512,47.6,-122.3,180.0,0.0,gsv,True\n' % PANO)
        monkeypatch.chdir(tmp_path)
        DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '-c', str(csv_path),
                             '--skip-depth', *flags])

    def test_a_refusal_writes_the_flagged_latch_and_pace_state(self, tmp_path, monkeypatch):
        latch, pace = tmp_path / 'my-latch', tmp_path / 'my-pace'
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        self.call_main(tmp_path, monkeypatch, '--depth-block-latch', str(latch), '--depth-pace-state', str(pace))

        assert gsv._block_latch_age_hours(str(latch)) is not None
        assert gsv._block_latch_age_hours(gsv.default_block_latch_path()) is None
        assert pace.exists() and not os.path.exists(gsv.default_pace_state_path())

    def test_a_second_main_in_one_process_asks_photometa_again(self, tmp_path, monkeypatch):
        gsv._photometa_run.given_up = True          # what a previous in-process city left behind
        asked = stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        self.call_main(tmp_path, monkeypatch)

        assert asked == [PANO]

    def test_a_fresh_flagged_latch_is_what_the_image_phase_reads(self, tmp_path, monkeypatch):
        latch = tmp_path / 'my-latch'
        gsv._write_block_latch(str(latch))
        asked = stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        self.call_main(tmp_path, monkeypatch, '--depth-block-latch', str(latch))

        assert asked == []
        assert (tmp_path / 'storage' / PANO[:2] / (PANO + '.jpg')).exists()


class TestRunOwnsTheImagePhasesPerRunState:
    """Round two: the per-run photometa memory and the image phase's host-state paths were set in main() only,
    so run() - the in-process seam tests and any multi-city caller use - inherited the last run's given_up and
    read the default latch while its depth phase read depth_block_latch."""

    @staticmethod
    def call_run(tmp_path, **kwargs):
        import DownloadRunner
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text('pano_id,width,height,lat,lng,camera_heading,camera_pitch,source,has_labels\n'
                            '%s,1024,512,47.6,-122.3,180.0,0.0,gsv,True\n' % PANO)
        os.makedirs(tmp_path / 'storage', exist_ok=True)
        DownloadRunner.run('sidewalk-test.invalid', str(tmp_path / 'storage'), pano_metadata_csv=str(csv_path),
                           skip_depth=True, **kwargs)

    def test_each_run_starts_with_a_fresh_photometa_memory(self, tmp_path, monkeypatch):
        gsv._photometa_run.given_up = True          # what a previous in-process city left behind
        asked = stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        self.call_run(tmp_path)

        assert asked == [PANO]

    def test_run_hands_its_latch_to_the_image_phase(self, tmp_path, monkeypatch):
        latch = tmp_path / 'my-latch'
        gsv._write_block_latch(str(latch))
        asked = stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        self.call_run(tmp_path, depth_block_latch=str(latch))

        assert asked == []
        assert (tmp_path / 'storage' / PANO[:2] / (PANO + '.jpg')).exists()

    def test_run_hands_its_pace_state_to_the_image_phase(self, tmp_path, monkeypatch):
        pace = tmp_path / 'my-pace'
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        self.call_run(tmp_path, depth_block_latch=str(tmp_path / 'my-latch'), depth_pace_state=str(pace))

        assert pace.exists() and not os.path.exists(gsv.default_pace_state_path())


# --- review item 5: the holes the tests lens found ----------------------------------------------------------

class TestTheFallbackSeamsStillRaiseAndStillFallBack:
    def test_a_probe_network_failure_raises_through_both_seams(self, monkeypatch):
        """refetch_panos books resolve_zoom_and_dims' None as the PERMANENT 'gone', so a wrapper that swallowed
        a probe blip into None would ledger a live pano as retired (review 5b)."""
        stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))

        def blip(url, session, stream=False):
            raise requests.ConnectionError('probe blip')

        monkeypatch.setattr(gsv_tiles, '_get_response', blip)
        with pytest.raises(requests.ConnectionError):
            gsv.resolve_frame(pano_info(1024, 512))
        with pytest.raises(requests.ConnectionError):
            gsv.resolve_zoom_and_dims(pano_info(1024, 512))

    @pytest.mark.parametrize('msg2', [[None, None, None], [None, None, None, [[], [512, 512]]]],
                             ids=['no-image-sizes', 'empty-image-sizes'])
    def test_an_ok_envelope_without_levels_is_photometa_trouble(self, monkeypatch, msg2):
        """Not "gone" (None) and not an IndexError out of resolve_frame: photometa trouble, so the probe
        answers (review 5c; gsv.py's unreadable-levels lines were uncovered locally and in CI)."""
        api = pytest.importorskip('streetlevel.streetview.api')
        monkeypatch.setattr(api, 'find_panorama_by_id', lambda *a, **k: [None, [[[1], [None, PANO], msg2]]])

        with pytest.raises(gsv.DepthPayloadError):
            gsv._fetch_image_levels(PANO, object())

        count_probes(monkeypatch, 5)
        monkeypatch.setattr(api, 'find_panorama_by_id', lambda *a, **k: [None, [[[1], [None, PANO], msg2]]])
        assert gsv.resolve_frame(pano_info(1024, 512)) == gsv.ResolvedFrame(1024, 512, 5, True, None, 'probe')

    def test_response_code_3_is_read_as_levels(self, monkeypatch):
        """1 and 3 are both OK in the envelope both seams share; nothing fed a code 3 before (review NIT)."""
        api = pytest.importorskip('streetlevel.streetview.api')
        monkeypatch.setattr(api, 'find_panorama_by_id', lambda *a, **k: [
            None, [[[3], [None, PANO], [None, None, None, [[[[256, 512]], [[512, 1024]]], [512, 512]]]]]])

        assert gsv._fetch_image_levels(PANO, object()) == gsv.ImageLevels([(512, 256), (1024, 512)], (512, 512))


class TestNoPerPanoWarningOnAFallbackRun:
    """The once-per-run test counts one exact phrase; any OTHER per-pano WARNING on a fallback path - one
    cron-mail line per new pano for six hours - passed it (review 5e)."""

    def test_a_latched_run_prints_no_warning_at_all(self, tmp_path, monkeypatch, capsys):
        fresh_latch()
        stub_photometa(monkeypatch, TWO_LEVELS)
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 3, 'latchedQuietPano')

        assert 'WARNING' not in capsys.readouterr().out

    def test_a_failing_photometa_run_prints_one_warning_however_many_panos(self, tmp_path, monkeypatch, capsys):
        stub_photometa(monkeypatch, error=gsv.DepthPayloadError('photometa down'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 5, 'failingQuietPano')

        assert capsys.readouterr().out.count('WARNING') == 1

    def test_a_refused_run_prints_one_warning_however_many_panos(self, tmp_path, monkeypatch, capsys):
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 3, 'refusedQuietPano')

        assert capsys.readouterr().out.count('WARNING') == 1


class TestOnlyGooglesRefusalLatchesFromPhotometa:
    """#172 final review, cross-PR items 1-3: the photometa arm latched on ANY RetryError. The photometa session's
    forcelist is [429, 500, 502, 503, 504], so a 5xx storm ends in exactly that exception - and a latch stands
    every city's depth phase down for six hours and puts every city's GSV images on probation. The line is
    gsv.pushback_reason's, the one the image loop's push-back breaker draws (D2): 5xx is weather."""

    @pytest.mark.parametrize('status', [500, 503, 504])
    def test_a_5xx_retry_error_is_an_ordinary_failure_and_never_latches(self, monkeypatch, capsys, status):
        from test_gsv_stitcher import probe_retry_error
        gsv._write_pace_state(gsv.default_pace_state_path(), 0.25, 150)
        recorded = []
        monkeypatch.setattr(gsv, 'record_google_refusal', lambda *a, **k: recorded.append(a) or True)
        stub_photometa(monkeypatch, error=probe_retry_error(status))
        count_probes(monkeypatch, 5)

        frame = gsv.resolve_frame(pano_info(1024, 512))

        assert frame == gsv.ResolvedFrame(1024, 512, 5, True, None, 'probe'), 'the probe still answers'
        assert gsv._block_latch_age_hours(gsv.default_block_latch_path()) is None
        assert recorded == [], 'no refusal is recorded for weather'
        assert gsv._load_pace_state(gsv.default_pace_state_path())[1] == 150, 'the earned pace survives'
        assert gsv._photometa_run.consecutive_failures == 1
        assert not gsv._photometa_run.given_up, 'one 5xx is one of PHOTOMETA_MAX_CONSECUTIVE_FAILURES'
        out = capsys.readouterr().out
        assert 'refused' not in out and 'photometa did not answer' in out

    @pytest.mark.parametrize('error', ['retry429', 'blocked'])
    def test_a_refusal_still_latches_through_record_google_refusal(self, monkeypatch, tmp_path, error):
        from test_gsv_stitcher import probe_retry_error
        exc = probe_retry_error(429) if error == 'retry429' else gsv.DepthBlockedError('HTTP 403')
        latch, pace = str(tmp_path / 'latch'), str(tmp_path / 'pace')
        monkeypatch.setattr(gsv, 'image_pace_state_path', pace)
        calls = []
        real = gsv.record_google_refusal
        monkeypatch.setattr(gsv, 'record_google_refusal', lambda *a: calls.append(a) or real(*a))
        stub_photometa(monkeypatch, error=exc)
        count_probes(monkeypatch, 5)

        gsv.resolve_frame(pano_info(1024, 512), block_latch_path=latch)

        assert calls == [(latch, pace)], "the one refusal bookkeeper, with this run's two paths"
        assert gsv._block_latch_age_hours(latch) is not None
        assert gsv._photometa_run.given_up

    def test_three_5xx_storms_give_photometa_up_for_the_run_without_latching(self, tmp_path, monkeypatch):
        from test_gsv_stitcher import probe_retry_error
        asked = stub_photometa(monkeypatch, error=probe_retry_error(503))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)

        download_all(tmp_path, 5, 'stormPano')

        assert len(asked) == gsv.PHOTOMETA_MAX_CONSECUTIVE_FAILURES
        assert gsv._block_latch_age_hours(gsv.default_block_latch_path()) is None

    def test_an_unwritable_latch_is_said_not_claimed(self, monkeypatch, capsys, caplog, tmp_path):
        """Item 3: the WARNING used to promise the depth phase would stand down whatever the latch write did."""
        latch = str(tmp_path / 'no-such-dir' / 'latch')
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)

        with caplog.at_level(logging.ERROR):
            gsv.resolve_frame(pano_info(1024, 512), block_latch_path=latch)

        out = capsys.readouterr().out
        assert 'WARNING - Google refused a photometa request' in out
        assert 'will stand down' not in out
        assert 'could not be written' in out
        refusal = [r.getMessage() for r in caplog.records if 'refused the photometa request' in r.getMessage()]
        assert refusal and all('could not be written' in m for m in refusal)

    def test_a_written_latch_still_says_the_depth_phase_stands_down(self, monkeypatch, capsys, tmp_path):
        latch = str(tmp_path / 'latch')
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)

        gsv.resolve_frame(pano_info(1024, 512), block_latch_path=latch)

        out = capsys.readouterr().out
        assert 'the depth phase will stand down' in out and latch in out


class TestTheTwoLatchPlumbingsAgree:
    """#172 final review, cross-PR item 4: one latch path set two ways - download_panorama_images' own
    block_latch_path (the push-back breaker's) and gsv.image_block_latch_path (photometa's, since download_pano
    carries no path). DownloadRunner.run sets both from --depth-block-latch, but nothing held a direct caller of
    download_panorama_images to it: photometa's refusal landed in one file and the breaker's probation read
    another."""

    def test_a_photometa_refusal_lands_on_the_path_the_image_phase_was_given(self, tmp_path, monkeypatch):
        import DownloadRunner
        given_latch, given_pace = tmp_path / 'given-latch', tmp_path / 'given-pace'
        module_latch, module_pace = tmp_path / 'module-latch', tmp_path / 'module-pace'
        monkeypatch.setattr(gsv, 'image_block_latch_path', str(module_latch))
        monkeypatch.setattr(gsv, 'image_pace_state_path', str(module_pace))
        stub_photometa(monkeypatch, error=gsv.DepthBlockedError('HTTP 403'))
        count_probes(monkeypatch, 5)
        red_tiles(monkeypatch)
        storage = tmp_path / 'storage'
        storage.mkdir()

        DownloadRunner.download_panorama_images(
            str(storage), [dict(pano_info(1024, 512), source='gsv')],
            block_latch_path=str(given_latch), pace_state_path=str(given_pace))

        assert gsv._block_latch_age_hours(str(given_latch)) is not None
        assert given_pace.exists()
        assert not module_latch.exists() and not module_pace.exists()
        assert (gsv.image_block_latch_path, gsv.image_pace_state_path) == (str(module_latch), str(module_pace)), \
            'scoped to the call, and restored after it'

    def test_with_no_path_given_both_read_the_module_paths(self, tmp_path, monkeypatch):
        """The fallback order is one definition: explicit, then the module paths run() sets, then the default."""
        module_latch = tmp_path / 'module-latch'
        monkeypatch.setattr(gsv, 'image_block_latch_path', str(module_latch))
        monkeypatch.setattr(gsv, 'image_pace_state_path', None)
        assert gsv.image_host_state_paths() == (str(module_latch), gsv.default_pace_state_path())
        assert gsv.image_host_state_paths('x', 'y') == ('x', 'y')
        monkeypatch.setattr(gsv, 'image_block_latch_path', None)
        assert gsv.image_host_state_paths() == (gsv.default_block_latch_path(), gsv.default_pace_state_path())

    def test_the_scope_is_restored_when_the_loop_raises(self, tmp_path, monkeypatch):
        """#172 verification NIT 1: the docstring promises a restore on every exit, and SIGTERM arrives in the
        loop as SystemExit(143) (#49). Without the try/finally the module paths would keep the call's pair."""
        import DownloadRunner
        module_latch, module_pace = str(tmp_path / 'module-latch'), str(tmp_path / 'module-pace')
        monkeypatch.setattr(gsv, 'image_block_latch_path', module_latch)
        monkeypatch.setattr(gsv, 'image_pace_state_path', module_pace)

        def stopped(storage_path, pano_info):
            assert gsv.image_block_latch_path == str(tmp_path / 'given-latch'), 'scoped inside the loop'
            raise SystemExit(143)

        monkeypatch.setattr(DownloadRunner, 'download_pano', stopped)
        storage = tmp_path / 'storage'
        storage.mkdir()

        with pytest.raises(SystemExit):
            DownloadRunner.download_panorama_images(
                str(storage), [dict(pano_info(1024, 512), source='gsv')],
                block_latch_path=str(tmp_path / 'given-latch'), pace_state_path=str(tmp_path / 'given-pace'))

        assert (gsv.image_block_latch_path, gsv.image_pace_state_path) == (module_latch, module_pace)
