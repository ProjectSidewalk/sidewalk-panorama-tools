"""Tests for the GSV tile stitcher: grid arithmetic (#44), failed-tile handling (#45), stitch geometry,
and the atomic image save. Network-free throughout - tile downloads and the zoom probes are stubbed at the
gsv module boundary, except in the #166 probe-status classes (TestAPermanentVerdictNeedsA200,
TestTheFrameProbeNeedsA200), which stub below it at the transport adapter so the real _get_response runs."""

import asyncio
import collections
import logging
import os
import time
from io import BytesIO
from types import SimpleNamespace

import aiohttp
import numpy as np
import pytest
import requests
from PIL import Image
from requests.adapters import BaseAdapter, HTTPAdapter
from requests.structures import CaseInsensitiveDict

from downloaders import gsv
from sidewalk_panorama_tools import gsv_tiles
from downloaders.common import DownloadResult
from test_gsv_tile_contract import MIXED_BLOCK, fixture_bytes, fixture_image

RED = (200, 30, 30)
BLUE = (30, 30, 200)
YELLOW = (220, 220, 30)


def jpeg_bytes(color, size=(512, 512)):
    buf = BytesIO()
    Image.new('RGB', size, color).save(buf, 'jpeg')
    return buf.getvalue()


def assert_color(pixel, expected):
    """JPEG is lossy; solid blocks decode within a few counts of the encoded color."""
    assert all(abs(channel - want) <= 16 for channel, want in zip(pixel, expected)), \
        "pixel %r is not %r" % (pixel, expected)


class TestGridArithmetic:
    """#44: the tile grid must follow the requested zoom, not the full-resolution dimensions."""

    @pytest.mark.parametrize('width,max_zoom', [(16384, 5), (13312, 5), (4096, 3), (3328, 3), (512, 0)])
    def test_max_zoom_inferred_from_reported_width(self, width, max_zoom):
        assert gsv._pano_max_zoom(width) == max_zoom

    @pytest.mark.parametrize('width,height,zoom,expected', [
        (16384, 8192, 5, (16384, 8192)),
        (16384, 8192, 3, (4096, 2048)),   # each zoom step halves both axes
        (13312, 6656, 3, (3328, 1664)),
        (3328, 1664, 3, (3328, 1664)),    # native zoom-3 pano: no scaling
    ])
    def test_dims_at_zoom(self, width, height, zoom, expected):
        assert gsv._dims_at_zoom(width, height, zoom) == expected

    def test_grid_at_zoom3_full_res_pano(self):
        """The #44 discriminator: a 16384x8192 pano at zoom 3 has 8x4 = 32 real tiles. The pre-#44 code
        requested the full-resolution 32x16 = 512 grid, of which 480 are out of range - the imagery then
        filled 1/16 of the canvas and the pano was saved mostly black, as success."""
        tiles = gsv._generate_tile_urls('panoA', 16384, 8192, 3)

        assert len(tiles) == 32
        assert {(x, y) for x, y, _ in tiles} == {(x, y) for x in range(8) for y in range(4)}
        assert all('zoom=3' in url and 'panoid=panoA' in url for _, _, url in tiles)

    def test_grid_at_zoom3_13312_pano(self):
        tiles = gsv._generate_tile_urls('panoA', 13312, 6656, 3)
        assert {(x, y) for x, y, _ in tiles} == {(x, y) for x in range(7) for y in range(4)}

    def test_grid_at_max_zoom_matches_the_old_arithmetic(self):
        """At the pano's own max zoom the grid equals what the pre-#44 code computed - the common (zoom 5)
        path is unchanged by this fix."""
        assert len(gsv._generate_tile_urls('p', 16384, 8192, 5)) == 32 * 16
        assert len(gsv._generate_tile_urls('p', 13312, 6656, 5)) == 26 * 13

    @pytest.mark.parametrize('width', [0, -1, None, float('nan'), float('inf'), float('-inf')])
    def test_pano_max_zoom_rejects_a_nonsense_width_by_name(self, width):
        """Reported dims are validated for None upstream but not for these. Left alone the arithmetic fails
        three different unhelpful ways - 'math domain error' from log2 on <= 0, 'cannot convert float NaN to
        integer' and OverflowError from ceil on non-finite input - and none of them name the pano, which is
        all an operator gets from scrape.log. NaN is the one that needs isfinite: NaN <= 0 is False, so it
        walks straight past a bounds check. (Raised by Copilot on #68.)"""
        with pytest.raises(ValueError, match='width'):
            gsv._pano_max_zoom(width)


# Per-zoom dimensions Google's own photometa reports, captured from 13 live panos spanning 2007-2025 and
# eight cities. This is the ground truth behind _dims_at_zoom: every level is the full width halved once per
# zoom step below the pano's max, including for the non-power-of-two widths (13312, 5376, 3328) that would
# have broken an "image at zoom z is always 512*2**z wide" reading of the API. Two of these panos also stop
# short of zoom 5 - DC-hist has four levels, Paris-hist five - which is what makes _pano_max_zoom's inference
# from the reported width load-bearing rather than decorative.
OBSERVED_PHOTOMETA = [
    ('Seattle 2022-09', [(512, 256), (1024, 512), (2048, 1024), (4096, 2048), (8192, 4096), (16384, 8192)]),
    ('NYC 2024-08', [(512, 256), (1024, 512), (2048, 1024), (4096, 2048), (8192, 4096), (16384, 8192)]),
    ('SF 2025-10', [(512, 256), (1024, 512), (2048, 1024), (4096, 2048), (8192, 4096), (16384, 8192)]),
    ('London 2022-07', [(512, 256), (1024, 512), (2048, 1024), (4096, 2048), (8192, 4096), (16384, 8192)]),
    ('Sydney 2014-11', [(416, 208), (832, 416), (1664, 832), (3328, 1664), (6656, 3328), (13312, 6656)]),
    ('Tokyo 2018-05', [(416, 208), (832, 416), (1664, 832), (3328, 1664), (6656, 3328), (13312, 6656)]),
    ('Paris 2013-06', [(416, 208), (832, 416), (1664, 832), (3328, 1664), (6656, 3328), (13312, 6656)]),
    ('NYC-hist 2011-08', [(416, 208), (832, 416), (1664, 832), (3328, 1664), (6656, 3328), (13312, 6656)]),
    ('DC-hist 2007-11', [(416, 208), (832, 416), (1664, 832), (3328, 1664)]),
    ('Paris-hist 2016-12', [(336, 168), (672, 336), (1344, 672), (2688, 1344), (5376, 2688)]),
]


class TestGridArithmeticAgainstRealPhotometa:
    @pytest.mark.parametrize('name,sizes', OBSERVED_PHOTOMETA)
    def test_max_zoom_matches_the_number_of_levels_google_reports(self, name, sizes):
        full_width = sizes[-1][0]
        assert gsv._pano_max_zoom(full_width) == len(sizes) - 1, name

    @pytest.mark.parametrize('name,sizes', OBSERVED_PHOTOMETA)
    def test_dims_at_every_zoom_match_what_google_reports(self, name, sizes):
        full_width, full_height = sizes[-1]
        for zoom, expected in enumerate(sizes):
            assert gsv._dims_at_zoom(full_width, full_height, zoom) == expected, \
                '%s: zoom %d' % (name, zoom)

    @pytest.mark.parametrize('name,sizes', OBSERVED_PHOTOMETA)
    def test_the_absolute_zoom_reading_is_ruled_out(self, name, sizes):
        """Discrimination for the test above: an implementation that returned 512*2**zoom (the other
        plausible reading of the API, and the one that would make #44's fix wrong on old panos) has to
        disagree with Google somewhere in this table."""
        naive = [(512 * 2 ** z, 256 * 2 ** z) for z in range(len(sizes))]
        if sizes[-1][0] not in (16384,):     # power-of-two panos are where the two readings coincide
            assert naive != [tuple(s) for s in sizes], name

    def test_grid_native_zoom3_pano(self):
        """Old panos whose reported dims already ARE the zoom-3 dims - the one case the old code got right."""
        tiles = gsv._generate_tile_urls('p', 3328, 1664, 3)
        assert {(x, y) for x, y, _ in tiles} == {(x, y) for x in range(7) for y in range(4)}


class _FakeResponse:
    def __init__(self, headers, body=b'', url='https://tile.invalid/cbk?output=tile'):
        self.headers = headers
        self._body = body
        # str(ClientResponseError) reads request_info.real_url, so the fake needs one.
        self.request_info = SimpleNamespace(real_url='https://tile.invalid')
        self.history = ()
        self.status = 200
        # The landing URL after redirects - aiohttp's ClientResponse.url. _fetch_tile reads it for Google's
        # interstitial markers (#162).
        self.url = url
        self.content = self

    async def read(self):
        return self._body


class _FakeSession:
    def __init__(self, response):
        self._response = response

    def get(self, url, **kwargs):
        response = self._response

        class _Ctx:
            async def __aenter__(self):
                return response

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def fetch_tile(response, tile=(3, 1, 'https://tile.invalid')):
    import asyncio
    return asyncio.run(gsv._fetch_tile(_FakeSession(response), tile))


class TestFetchTile:
    def test_missing_content_type_raises_client_response_error_not_key_error(self):
        """A response with no Content-Type header must raise the same retryable error as a wrong one -
        the pre-#45 code raised a bare KeyError, which is in neither backoff tuple."""
        with pytest.raises(aiohttp.ClientResponseError):
            fetch_tile(_FakeResponse(headers={}))

    def test_non_jpeg_content_type_names_the_tile_and_type(self):
        with pytest.raises(aiohttp.ClientResponseError) as excinfo:
            fetch_tile(_FakeResponse(headers={'Content-Type': 'text/html'}))
        message = str(excinfo.value)
        assert 'text/html' in message
        assert '(3, 1)' in message

    def test_jpeg_content_type_returns_coords_and_bytes(self):
        body = jpeg_bytes(RED, (4, 4))
        assert fetch_tile(_FakeResponse(headers={'Content-Type': 'image/jpeg'}, body=body)) == (3, 1, body)

    def test_jpeg_with_parameter_suffix_is_accepted(self):
        # Parity with the historical `[0:10] != "image/jpeg"` prefix check.
        body = jpeg_bytes(RED, (4, 4))
        response = _FakeResponse(headers={'Content-Type': 'image/jpeg; charset=UTF-8'}, body=body)
        assert fetch_tile(response) == (3, 1, body)

    def test_retrying_variant_wraps_the_bare_fetch(self):
        assert gsv._download_tile is not gsv._fetch_tile
        assert gsv._download_tile.__wrapped__ is gsv._fetch_tile


class TestPartitionTileResults:
    def test_splits_successes_from_exceptions(self):
        """The #45 crash: gather(return_exceptions=True) hands back exception OBJECTS, and the pre-#45
        stitch loop subscripted them - TypeError: 'ClientResponseError' object is not subscriptable."""
        tiles = [(0, 0, 'u0'), (1, 0, 'u1'), (2, 0, 'u2')]
        boom = RuntimeError('tile failed')
        results = [(0, 0, b'aa'), boom, (2, 0, b'cc')]

        ok, failed = gsv._partition_tile_results(tiles, results)

        assert ok == [(0, 0, b'aa'), (2, 0, b'cc')]
        assert failed == [((1, 0), boom)]

    def test_all_good_yields_no_failures(self):
        tiles = [(0, 0, 'u0')]
        ok, failed = gsv._partition_tile_results(tiles, [(0, 0, b'aa')])
        assert (ok, failed) == ([(0, 0, b'aa')], [])

    def test_a_bare_base_exception_is_not_swallowed_into_the_failed_list(self):
        """download_panorama_images catches Exception, not BaseException. Capturing a CancelledError here
        and re-raising it from download_single_pano would sail past that handler and abort the whole run
        instead of failing one pano, so it has to propagate as itself."""
        tiles = [(0, 0, 'u0'), (1, 0, 'u1')]
        results = [(0, 0, b'aa'), asyncio.CancelledError()]

        with pytest.raises(asyncio.CancelledError):
            gsv._partition_tile_results(tiles, results)

    def test_ordinary_exceptions_are_still_captured(self):
        tiles = [(0, 0, 'u0')]
        boom = aiohttp.ClientError('nope')
        ok, failed = gsv._partition_tile_results(tiles, [boom])
        assert (ok, failed) == ([], [((0, 0), boom)])


class TestTileRetryErrors:
    def test_a_plain_request_timeout_is_retryable(self):
        """asyncio.TimeoutError is NOT an aiohttp.ClientError, so before this it got zero retries - and
        since one failed tile now fails the whole pano, an unretried timeout costs a whole download."""
        assert issubclass(asyncio.TimeoutError, gsv._TILE_RETRY_ERRORS)

    def test_the_aiohttp_client_error_family_is_retryable(self):
        for name in ('ClientError', 'ClientResponseError', 'ServerConnectionError',
                     'ServerDisconnectedError', 'ClientHttpProxyError', 'ServerTimeoutError'):
            assert issubclass(getattr(aiohttp, name), gsv._TILE_RETRY_ERRORS), name

    def test_a_programming_error_is_not_retried(self):
        """Backoff on a KeyError or a TypeError would turn a bug into ten slow bugs."""
        for exc in (KeyError, TypeError, ValueError, AttributeError):
            assert not issubclass(exc, gsv._TILE_RETRY_ERRORS), exc


def _slow_slots(monkeypatch):
    """Make every fan-out slot acquisition take a measurable 20 ms, so a slot wait is never exactly 0.0."""
    real = asyncio.Semaphore

    class _SlowSemaphore(real):
        async def acquire(self):
            await asyncio.sleep(0.02)
            return await super().acquire()

    monkeypatch.setattr(gsv_tiles.asyncio, 'Semaphore', _SlowSemaphore)


class _StatusSession:
    """A ClientSession stand-in whose every tile answers `status`, or whatever `answer(url, attempt)` says.

    An int answer is raised as the ClientResponseError that aiohttp's `raise_for_status=True` raises on
    entering the request context - which is where the real one comes from, and the contract test pins that
    the fan-out opens its session with that flag. An exception instance is raised as it is (a ClientResponseError
    carrying a redirect's landing URL, say); anything else is returned as the response. `requests`
    counts every request made, which is the number this whole issue (#162) is about.

    `await_first` yields to the loop before answering, so a fan-out's concurrent requests are genuinely in
    flight together - without it every request completes inside its own task's first step and nothing that
    depends on concurrency (the abandonment's slot check) is exercised at all. `delay` makes each answer take
    that many real seconds, for what depends on time spent queued behind the fan-out's slots.
    """

    def __init__(self, status=None, await_first=False, answer=None, delay=0):
        self.requests = 0
        self.attempts = collections.Counter()
        self._answer = answer if answer is not None else (lambda url, attempt: status)
        self._await_first = await_first
        self._delay = delay

    def get(self, url, **kwargs):
        self.requests += 1
        self.attempts[url] += 1
        outcome = self._answer(url, self.attempts[url])
        await_first = self._await_first
        delay = self._delay

        class _Ctx:
            async def __aenter__(self):
                if await_first or delay:
                    await asyncio.sleep(delay)
                if isinstance(outcome, int):
                    raise aiohttp.ClientResponseError(SimpleNamespace(real_url='https://tile.invalid'), (),
                                                      status=outcome, message='x')
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


TILE = (3, 1, 'https://tile.invalid/cbk?output=tile&x=3&y=1')


class TestATileRefusalIsNotRetried:
    """#162: a tile Google refuses is push-back, and retrying it ten times is how a soft refusal escalates.

    Measured on master against a local 429 server: 10 requests per tile, 5,120 per 16384-wide pano, ~248 s
    of backoff sleep per tile, and one `backoff` log line per retry - about 1 MB of scrape.log per pano. The
    tile path now answers each HTTP class differently: 429/403 is push-back and never retried, any other 4xx
    is this pano's problem and not retried either, and only 5xx/408/network trouble is weather worth waiting
    out - bounded per wait and in total.
    """

    @pytest.mark.parametrize('status', [429, 403])
    def test_a_refusal_status_raises_the_pushback_error_backoff_cannot_catch(self, status):
        with pytest.raises(gsv.TilePushbackError) as excinfo:
            asyncio.run(gsv._fetch_tile(_StatusSession(status), TILE))

        assert excinfo.value.status == status
        assert (excinfo.value.x, excinfo.value.y) == (3, 1)
        # The whole mechanism: backoff retries only what is in this tuple, so the refusal must not be in it.
        assert not isinstance(excinfo.value, gsv._TILE_RETRY_ERRORS)

    def test_the_retrying_variant_makes_exactly_one_request_on_a_429(self):
        session = _StatusSession(429)

        with pytest.raises(gsv.TilePushbackError):
            asyncio.run(gsv._download_tile(session, TILE))

        assert session.requests == 1

    def test_a_404_is_not_retried_either_but_stays_an_ordinary_failure(self, monkeypatch):
        """A 404 is not push-back - it says nothing about this host - but ten more asks will not make the
        tile exist. Every retired pano measured answers 200 with a black body, not a 4xx, so nothing that
        used to succeed on a retry is lost."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)     # a regression fails fast, not after 2 min asleep
        session = _StatusSession(404)

        with pytest.raises(aiohttp.ClientResponseError) as excinfo:
            asyncio.run(gsv._download_tile(session, TILE))

        assert session.requests == 1
        assert excinfo.value.status == 404
        assert not isinstance(excinfo.value, gsv.TilePushbackError)

    def test_a_503_is_still_retried_to_the_try_budget_and_logs_nothing(self, monkeypatch, caplog):
        """Weather keeps its retries. What it loses is backoff's own log line per retry: 512 tiles x 9
        INFO 'Backing off' + 512 ERROR 'Giving up' was the flood, and capping the logger at WARNING would
        still have left the 512 ERROR lines - so the decorator logs nothing and the pano owns its one line."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        session = _StatusSession(503)

        with caplog.at_level(logging.DEBUG, logger='backoff'):
            with pytest.raises(aiohttp.ClientResponseError):
                asyncio.run(gsv._download_tile(session, TILE))

        assert session.requests == gsv.TILE_MAX_TRIES
        assert [r for r in caplog.records if r.name == 'backoff'] == []

    def test_the_total_retry_time_is_bounded(self, monkeypatch):
        """The time budget is wired: with no seconds left, the first 503 is the last request. Without it, one
        bad tile could sleep ~4 minutes (expo to 256 s, uncapped) while the rest of the fan-out waits. (It is
        in the giveup predicate rather than backoff's max_time - see the queued-for-a-slot test.)"""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_SECONDS', 0)
        session = _StatusSession(503)

        with pytest.raises(aiohttp.ClientResponseError):
            asyncio.run(gsv._download_tile(session, TILE))

        assert session.requests == 1

    @pytest.mark.parametrize('landing', ['https://www.google.com/sorry/index?continue=x',
                                         'https://consent.google.com/ml?continue=x'])
    def test_a_200_that_landed_on_an_interstitial_is_pushback(self, landing, monkeypatch):
        """The depth phase's _raise_if_blocked rule, carried over by analogy - NOT measured on CBK. A
        captcha page would also fail the Content-Type check, but as a retried ClientResponseError."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)     # a regression fails fast, not after 2 min asleep
        response = _FakeResponse(headers={'Content-Type': 'text/html'}, url=landing)
        session = _StatusSession(answer=lambda url, attempt: response)

        with pytest.raises(gsv.TilePushbackError) as excinfo:
            asyncio.run(gsv._download_tile(session, TILE))

        assert session.requests == 1
        assert excinfo.value.landing_url == landing
        # The one scrape.log line the image loop writes carries this text, so it must name the landing.
        assert 'landed on %s' % landing in str(excinfo.value)

    @pytest.mark.parametrize('status', [503, 500, 404, 302])
    @pytest.mark.parametrize('real_url, history', [
        # The landing itself carries the marker - what raise_for_status reports for a redirect chain that
        # ends on the interstitial.
        ('https://www.google.com/sorry/index?continue=x', ()),
        ('https://consent.google.com/ml?continue=x', ()),
        # Only a hop does: the Location on the way there, with the landing somewhere unremarkable.
        ('https://tile.invalid/elsewhere',
         (SimpleNamespace(url='https://tile.invalid/cbk', headers={'Location': 'https://www.google.com/sorry/x'}),)),
    ])
    def test_an_interstitial_landing_is_pushback_whatever_its_status(self, status, real_url, history,
                                                                      monkeypatch):
        """#172 review (ops 1): the session raises for any non-2xx landing before the in-context URL check
        can see it, so a /sorry/ page served as 503 used to be RETRIED - 10 tries x (redirect + landing)
        per tile, ~10,240 requests for a pano whose block began mid-fan-out. The marker is the refusal,
        whatever status the page wears; a 429/403 landing was already push-back by its status."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)     # a regression fails fast, not after 2 min asleep
        error = aiohttp.ClientResponseError(SimpleNamespace(real_url=real_url), history, status=status,
                                            message='x')
        session = _StatusSession(answer=lambda url, attempt: error)

        with pytest.raises(gsv.TilePushbackError) as excinfo:
            asyncio.run(gsv._download_tile(session, TILE))

        assert session.requests == 1
        assert gsv.pushback_reason(excinfo.value) == 'interstitial'
        assert excinfo.value.status == status

    def test_a_plain_503_with_no_marker_anywhere_is_still_weather(self, monkeypatch):
        """The control for the test above: the same error without a marker keeps its retries."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        error = aiohttp.ClientResponseError(
            SimpleNamespace(real_url='https://tile.invalid/cbk'),
            (SimpleNamespace(url='https://tile.invalid/a', headers={'Location': 'https://tile.invalid/cbk'}),),
            status=503, message='x')
        session = _StatusSession(answer=lambda url, attempt: error)

        with pytest.raises(aiohttp.ClientResponseError) as excinfo:
            asyncio.run(gsv._download_tile(session, TILE))

        assert not isinstance(excinfo.value, gsv.TilePushbackError)
        assert session.requests == gsv.TILE_MAX_TRIES

    @pytest.mark.parametrize('error, final', [
        (aiohttp.ClientResponseError(None, (), status=404), True),
        (aiohttp.ClientResponseError(None, (), status=400), True),
        (aiohttp.ClientResponseError(None, (), status=408), False),   # request timeout: weather
        (aiohttp.ClientResponseError(None, (), status=500), False),
        (aiohttp.ClientResponseError(None, (), status=503), False),
        (aiohttp.ClientResponseError(None, (), status=200), False),   # the Content-Type check's shape
        (asyncio.TimeoutError(), False),
        (aiohttp.ClientConnectionError(), False),
    ])
    def test_the_give_up_rule(self, error, final):
        """The retry policy as a table, so a change to it is a change to this test rather than a surprise."""
        assert gsv._tile_error_is_final(error) is final

    def test_the_documented_bounds(self):
        """docs/downloader.md's retry table quotes these three numbers; the other tests read them back, so
        without this a change to any of them would pass silently."""
        assert (gsv.TILE_MAX_TRIES, gsv.TILE_RETRY_MAX_WAIT, gsv.TILE_RETRY_MAX_SECONDS) == (10, 32, 120)

    def test_the_wait_cap_is_read_when_a_tile_starts_retrying(self, monkeypatch):
        """What _tile_retry_waits exists for: `backoff.expo(max_value=32)` frozen at import would ignore the
        patch, and every test that zeroes the cap would sleep real seconds instead (#172 tests review, G09)."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        waits = gsv._tile_retry_waits()
        drawn = [next(waits) for _ in range(6)]

        # backoff 2.x's expo yields None first (it is primed with send(None)); 1.x's does not.
        assert [w for w in drawn if w is not None] == [0] * len([w for w in drawn if w is not None])
        assert any(w is not None for w in drawn)

    def test_the_retrying_variant_still_wraps_the_bare_fetch(self):
        """Every stub in this file and in test_image_downloaders.py patches one of these two names; a
        wrapper that stopped wrapping _fetch_tile would leave those stubs testing something else."""
        assert gsv._download_tile.__wrapped__ is gsv._fetch_tile


class TestStitchTiles:
    def test_pastes_at_offsets_and_crops_to_zoom_dims(self):
        tiles = [(0, 0, jpeg_bytes(RED)), (1, 0, jpeg_bytes(BLUE))]

        image = gsv._stitch_tiles(tiles, (700, 300), (700, 300))

        assert image.size == (700, 300)
        assert_color(image.getpixel((100, 100)), RED)
        assert_color(image.getpixel((650, 100)), BLUE)

    def test_upscales_to_final_dims_so_imagery_fills_the_frame(self):
        """The #44 symptom in miniature: the stitched zoom-native image must be scaled up to the reported
        dims, not pasted into a corner of a full-size black canvas."""
        tiles = [(0, 0, jpeg_bytes(RED)), (1, 0, jpeg_bytes(BLUE))]

        image = gsv._stitch_tiles(tiles, (1024, 512), (2048, 1024))

        assert image.size == (2048, 1024)
        assert_color(image.getpixel((300, 300)), RED)
        assert_color(image.getpixel((1800, 300)), BLUE)     # the right half is imagery, not black padding
        assert_color(image.getpixel((2047, 1023)), BLUE)    # ...all the way into the corner

    def test_black_padding_on_a_real_edge_tile_is_cropped_away(self):
        """Google pads a short edge tile to a full 512 body with black rather than returning it true-size
        (pinned on real bytes in test_gsv_tile_contract). The crop to zoom_dims is what removes that
        padding, so the padding must never survive into the saved pano."""
        edge = fixture_bytes('z3_edge_bottom.jpg')          # 512 body, ~383 black rows at the bottom
        tiles = [(0, 0, jpeg_bytes(RED)), (0, 1, edge)]

        # The zoom-3 image this tile came from is 1664 tall: 3 full rows + 128 real rows in the last.
        image = gsv._stitch_tiles(tiles, (512, 512 + 128), (512, 512 + 128))

        assert image.size == (512, 640)
        assert image.convert('L').getextrema()[1] > 0
        bottom_rows = np.asarray(image.convert('L'))[512:]
        assert (bottom_rows == 0).mean() < 0.5, \
            'the black padding below the real imagery was not cropped off'


class TestStitchTilesWithMixedBodySizes:
    """The regression this PR review turned up: cbk answers some zoom-5 positions with a 512 body and
    others with a load-shed 256 body, in the SAME fan-out. Pasting bodies at the nominal 512 grid pitch
    without scaling them to the cell size leaves 3/4 of every degraded cell black - and the pano is saved
    as success. The pre-#44 `img.resize((512, 512))` was what absorbed this; see test_gsv_tile_contract
    for the captured evidence and the proof that a degraded body is the same cell at half scale."""

    def test_all_degraded_bodies_still_fill_the_frame(self):
        """The uniform case: every body comes back at half size. The stitch is then simply done at the
        smaller cell size and upscaled once at the end - no black anywhere."""
        tiles = [(0, 0, jpeg_bytes(RED, (256, 256))), (1, 0, jpeg_bytes(BLUE, (256, 256)))]

        image = gsv._stitch_tiles(tiles, (1024, 512), (1024, 512))

        assert image.size == (1024, 512)
        assert (np.asarray(image.convert('L')) == 0).mean() == 0
        assert_color(image.getpixel((100, 100)), RED)
        assert_color(image.getpixel((900, 400)), BLUE)

    def test_mixed_body_sizes_leave_no_black_cells(self):
        """The mixed case, which is what production actually sees. Cell (1, 0) arrives at half size; its
        pixels must be scaled up to fill the whole cell, not left in the cell's top-left quadrant."""
        tiles = [(0, 0, jpeg_bytes(RED, (512, 512))), (1, 0, jpeg_bytes(BLUE, (256, 256))),
                 (0, 1, jpeg_bytes(BLUE, (512, 512))), (1, 1, jpeg_bytes(RED, (256, 256)))]

        image = gsv._stitch_tiles(tiles, (1024, 1024), (1024, 1024))

        assert (np.asarray(image.convert('L')) == 0).mean() == 0, \
            'a degraded cell was left partly black - the #44-class corruption this fix is about'
        # The degraded cells must carry their own colour across their FULL extent, corner included.
        assert_color(image.getpixel((1000, 100)), BLUE)
        assert_color(image.getpixel((600, 20)), BLUE)
        assert_color(image.getpixel((1000, 1000)), RED)

    def test_real_mixed_fanout_reconstructs_the_zoom4_ground_truth(self):
        """End of the chain, on real bytes: stitch the captured 2x2 zoom-5 neighbourhood (two 512 bodies,
        two 256 bodies, one real fan-out) and compare against the real zoom-4 tile covering the same pano
        region. cbk's zoom-4 image is 8192 wide, so the correct stitch downscaled to 512 IS that tile.

        This is the test that fails loudest on the unscaled paste: the degraded half of the block lands in
        quarter-cells and the comparison blows up."""
        tiles = [(x, y, fixture_bytes(name)) for name, x, y, _ in MIXED_BLOCK]
        # Grid coordinates are absolute; rebase the 2x2 block to (0, 0) so it stitches on its own.
        tiles = [(x - 8, y - 10, body) for x, y, body in tiles]

        stitched = gsv._stitch_tiles(tiles, (1024, 1024), (1024, 1024))
        got = np.asarray(stitched.resize((512, 512), Image.LANCZOS), float)
        want = np.asarray(fixture_image('z4_cover_4_5.jpg'), float)

        assert np.abs(got - want).mean() < 6.0, \
            ('the stitched real block does not match the zoom-4 tile covering the same region '
             '(mean|diff|=%.2f)' % np.abs(got - want).mean())
        assert (np.asarray(stitched.convert('L')) == 0).mean() == 0

    def test_a_degraded_cell_is_not_merely_left_black(self):
        """Discrimination: the assertions above would also pass if the stitcher dropped degraded tiles and
        filled their cells with a neighbour. Pin that the degraded cell carries ITS OWN imagery."""
        tiles = [(0, 0, jpeg_bytes(RED, (512, 512))), (1, 0, jpeg_bytes(YELLOW, (256, 256)))]

        image = gsv._stitch_tiles(tiles, (1024, 512), (1024, 512))

        assert_color(image.getpixel((100, 100)), RED)
        for probe in [(520, 10), (768, 256), (1023, 511)]:
            assert_color(image.getpixel(probe), YELLOW)

    def test_cell_size_is_the_largest_body_not_the_first_one(self):
        """Order independence: a fan-out whose first tile happens to be degraded must still stitch at the
        full cell size, or every full-size body would be thrown away."""
        degraded_first = [(0, 0, jpeg_bytes(RED, (256, 256))), (1, 0, jpeg_bytes(BLUE, (512, 512)))]
        full_first = [(0, 0, jpeg_bytes(BLUE, (512, 512))), (1, 0, jpeg_bytes(RED, (256, 256)))]

        assert gsv._stitch_cell_size(degraded_first) == (512, 512)
        assert gsv._stitch_cell_size(full_first) == (512, 512)
        assert gsv._stitch_tiles(degraded_first, (1024, 512), (1024, 512)).size == (1024, 512)

    def test_undersized_tile_count_reports_the_degradation(self):
        tiles = [(0, 0, jpeg_bytes(RED, (512, 512))), (1, 0, jpeg_bytes(BLUE, (256, 256))),
                 (2, 0, jpeg_bytes(BLUE, (256, 256)))]
        assert gsv._undersized_tile_count(tiles) == 2
        assert gsv._undersized_tile_count(tiles[:1]) == 0


class TestRejectMostlyBlackStitch:
    """Neither #44 nor the unscaled-paste regression is visible at the tile layer: out-of-range tiles are
    valid all-black JPEGs answered 200 OK (pinned on real bytes in test_gsv_tile_contract). The only place
    either shows up is the stitched frame, so that is where the guard belongs. Calibration: the repo's real
    13312x6656 sample_pano.jpg is 0.0% exactly-black, while the failure modes are 75-100%."""

    def test_black_fraction_of_a_fully_black_image(self):
        assert gsv._black_fraction(Image.new('RGB', (512, 256), (0, 0, 0))) == 1.0

    def test_black_fraction_of_real_imagery_is_nil(self):
        assert gsv._black_fraction(fixture_image('z4_cover_4_5.jpg')) < 0.01

    def test_black_fraction_is_exact_not_sampled_or_averaged(self):
        """Discrimination for the counting method. Every other row black is exactly 50%, and it is the one
        pattern both shortcuts get badly wrong: a NEAREST probe with an even stride samples only the black
        rows and says 100%, while an averaging downscale blends each pair and says 0%. Regular black/imagery
        banding is precisely what a tiling bug produces, so the count has to be exact."""
        striped = Image.new('RGB', (512, 512), (0, 0, 0))
        for row in range(1, 512, 2):
            striped.paste(Image.new('RGB', (512, 1), RED), (0, row))

        assert gsv._black_fraction(striped) == pytest.approx(0.5, abs=1e-9)

    def test_black_fraction_of_the_unscaled_paste_failure_mode(self):
        """A 512 cell holding a 256 body in its corner is exactly 75% black."""
        canvas = Image.new('RGB', (512, 512), (0, 0, 0))
        canvas.paste(Image.new('RGB', (256, 256), RED), (0, 0))
        assert 0.7 < gsv._black_fraction(canvas) < 0.8

    def test_mostly_black_stitch_is_rejected(self):
        canvas = Image.new('RGB', (512, 512), (0, 0, 0))
        canvas.paste(Image.new('RGB', (128, 128), RED), (0, 0))

        with pytest.raises(gsv.StitchedPanoMostlyBlackError) as excinfo:
            gsv._reject_mostly_black_stitch(canvas, 'panoZ', zoom=3)

        assert 'panoZ' in str(excinfo.value)

    def test_real_imagery_passes_the_guard(self):
        gsv._reject_mostly_black_stitch(fixture_image('z4_cover_4_5.jpg'), 'panoZ', zoom=5)

    def test_a_dark_but_real_frame_is_not_rejected(self):
        """False-positive guard: night imagery is dark, not exactly black. The check counts only exact
        zeros so a legitimately dark pano survives."""
        dark = Image.new('RGB', (512, 256), (3, 3, 4))
        assert gsv._black_fraction(dark) == 0.0
        gsv._reject_mostly_black_stitch(dark, 'panoZ', zoom=5)

    def test_the_threshold_leaves_room_for_a_partly_black_but_real_frame(self):
        """A third of the frame black (a tunnel mouth, a blown-out nadir) must still pass."""
        canvas = Image.new('RGB', (600, 300), (0, 0, 0))
        canvas.paste(Image.new('RGB', (400, 300), RED), (0, 0))
        gsv._reject_mostly_black_stitch(canvas, 'panoZ', zoom=5)


# The stitched JPEG is written through common.atomic_output_path, the same helper the depth artifacts and
# the Mapillary downloader use. Its contract - rename on success, remove the .part on any BaseException
# including SIGTERM's SystemExit, 0o664 on the result - is covered by tests/test_image_downloaders.py's
# TestAtomicOutputPath. What is pinned here instead is the pano-level consequence: a pano that fails to
# stitch leaves neither a .jpg nor a .part behind (see the end-to-end failure tests below).


# --- download_single_pano end to end (probes and tile fan-out stubbed) ---------------------------------------

def stub_probe(monkeypatch, pick_zoom):
    """Make the zoom probe pick `pick_zoom` without a network: probe requests for that zoom return a
    non-blank JPEG, every other zoom a black one (Google's no-imagery answer).

    Since #74 the probe is the FALLBACK - resolve_frame asks photometa first - so this also makes photometa
    unavailable, which is what routes a test onto the probe path. That half is not optional:
    tests/test_downscaled_sidecar.py imports this helper and is outside #74's file set, and without it every
    one of its downloads would send a real photometa request (streetlevel is installed in CI). Returns the
    list of probe URLs requested, in order.

    The pano is exactly the app's frame at `pick_zoom`: the probe's own tile, (0, 0), has imagery, and so does
    every tile inside the grid the probe arm's frame check (frame_covers_pano) computes, while the two tiles
    just past that grid are black - so the check lets it through. The grid is read off gsv._tile_grid as the
    check computes it, because the stub is not told the frame; before the check runs (the probe itself) only
    (0, 0) is inside. Every other zoom is black."""
    requested = []
    grid = [(1, 1)]
    real_tile_grid = gsv._tile_grid

    def recording_tile_grid(width, height, zoom):
        grid[0] = real_tile_grid(width, height, zoom)
        return grid[0]

    def fake_get_response(url, session, stream=False):
        requested.append(url)
        zoom = int(url.split('&zoom=')[1].split('&')[0])
        x = int(url.split('&x=')[1].split('&')[0])
        y = int(url.split('&y=')[1].split('&')[0])
        inside = zoom == pick_zoom and ((x, y) == (0, 0) or (x < grid[0][0] and y < grid[0][1]))
        return BytesIO(jpeg_bytes(RED if inside else (0, 0, 0), (16, 16)))

    monkeypatch.setattr(gsv_tiles, '_tile_grid', recording_tile_grid)

    def photometa_unavailable(pano_id, session):
        raise gsv.DepthPayloadError('stubbed: this test drives the probe path')

    monkeypatch.setattr(gsv_tiles, '_get_response', fake_get_response)
    monkeypatch.setattr(gsv, '_fetch_image_levels', photometa_unavailable)
    return requested


def stub_photometa(monkeypatch, sizes=None, tile_size=(512, 512), gone=False, error=None):
    """Make the image phase's photometa read (#74) answer without a network.

    `sizes` is the per-zoom (width, height) list Google would report, lowest first; `gone` answers code 2
    (not found); `error` is raised instead of answering. Returns the list of pano ids asked about, so a test
    can count photometa requests."""
    asked = []

    def fake_fetch_image_levels(pano_id, session):
        asked.append(pano_id)
        if error is not None:
            raise error
        if gone:
            return None
        return gsv.ImageLevels([tuple(s) for s in sizes], tuple(tile_size))

    monkeypatch.setattr(gsv, '_fetch_image_levels', fake_fetch_image_levels)
    return asked


def deny_probe(monkeypatch):
    """Fail the test if the two-tile zoom probe is sent at all."""
    def no_probe(*args, **kwargs):
        # pytest.fail raises a BaseException, which no `except Exception` in the code under test can swallow.
        pytest.fail('the zoom probe must not be sent when photometa answered')

    monkeypatch.setattr(gsv_tiles, '_get_response', no_probe)


def stub_tiles(monkeypatch, result_for_tile):
    """Replace the tile fan-out with canned per-tile results; records the tile list it was asked for."""
    requested = []

    async def fake_download_tiles(tiles):
        requested.extend(tiles)
        return [result_for_tile(tile) for tile in tiles]

    monkeypatch.setattr(gsv_tiles, '_download_tiles', fake_download_tiles)
    return requested


class TestDownloadSinglePano:
    def pano_info(self, pano_id='stitchPanoAAAAAAAAAAAA', width=1024, height=512):
        return {'pano_id': pano_id, 'width': width, 'height': height}

    def test_success_stitches_and_saves_at_reported_dims(self, tmp_path, monkeypatch):
        stub_probe(monkeypatch, pick_zoom=5)
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED if tile[0] == 0 else BLUE)))

        result = gsv.download_single_pano(str(tmp_path), self.pano_info())

        assert result == DownloadResult.success
        path = tmp_path / 'st' / 'stitchPanoAAAAAAAAAAAA.jpg'
        assert path.is_file()
        assert not (tmp_path / 'st' / 'stitchPanoAAAAAAAAAAAA.jpg.part').exists()
        with Image.open(path) as image:
            assert image.size == (1024, 512)
            assert_color(image.getpixel((100, 100)), RED)
            assert_color(image.getpixel((900, 100)), BLUE)

    def test_zoom3_pano_requests_the_zoom3_grid_and_fills_the_frame(self, tmp_path, monkeypatch):
        """#44 end to end. 8192x4096 is a size-reduced stand-in so the test does not allocate a 400 MB
        canvas - the shape fidelity of the arithmetic is covered against real photometa in
        TestGridArithmeticAgainstRealPhotometa. What matters here is that the requested grid follows the
        zoom (8x4, not the 16x8 full-res one) and that the imagery covers the whole reported frame."""
        stub_probe(monkeypatch, pick_zoom=3)
        requested = stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED)))

        result = gsv.download_single_pano(str(tmp_path), self.pano_info(width=8192, height=4096))

        # fallback_success, not success: this pano's own dims need zoom 4, so the zoom-3 stitch is upscaled
        # to reach them (#52 item 2, log.csv column 8). TestFallbackResolutionIsReported owns that split.
        assert result == DownloadResult.fallback_success
        assert {(x, y) for x, y, _ in requested} == {(x, y) for x in range(8) for y in range(4)}
        assert all('zoom=3' in url for _, _, url in requested)
        with Image.open(tmp_path / 'st' / 'stitchPanoAAAAAAAAAAAA.jpg') as image:
            assert image.size == (8192, 4096)
            for corner in [(10, 10), (8181, 10), (10, 4085), (8181, 4085), (4096, 2048)]:
                assert_color(image.getpixel(corner), RED)

    def test_a_real_four_level_pano_downloads_at_its_native_zoom(self, tmp_path, monkeypatch):
        """A real shape rather than a stand-in: 3328x1664 with only four zoom levels is the DC-2007 pano in
        TestGridArithmeticAgainstRealPhotometa. Its max zoom IS 3, so zoom 3 is native - the one case the
        pre-#44 code got right, and the one that must stay byte-for-byte unchanged. The 7x4 grid also has a
        partial last column (3328 = 6*512 + 256), which the crop has to handle."""
        stub_probe(monkeypatch, pick_zoom=3)
        requested = stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED)))

        result = gsv.download_single_pano(str(tmp_path), self.pano_info(width=3328, height=1664))

        assert result == DownloadResult.success
        assert {(x, y) for x, y, _ in requested} == {(x, y) for x in range(7) for y in range(4)}
        with Image.open(tmp_path / 'st' / 'stitchPanoAAAAAAAAAAAA.jpg') as image:
            assert image.size == (3328, 1664)
            assert gsv._black_fraction(image) == 0.0

    def test_a_fallback_and_a_native_zoom3_are_not_the_same_outcome(self, tmp_path, monkeypatch):
        """Guards the pair below from drifting apart: same picked zoom, same stubs, different verdict, and
        the only thing that differs is whether the pano's own dims need a zoom the download could not get."""
        stub_probe(monkeypatch, pick_zoom=3)
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED)))

        native = gsv.download_single_pano(str(tmp_path), self.pano_info('nativeZoom3AAAAAAAAAAA',
                                                                       width=3328, height=1664))
        upscaled = gsv.download_single_pano(str(tmp_path), self.pano_info('upscaledZoom3AAAAAAAAA',
                                                                         width=8192, height=4096))

        assert native == DownloadResult.success
        assert upscaled == DownloadResult.fallback_success

    def test_a_legacy_xml_beside_the_pano_is_ignored(self, tmp_path, monkeypatch):
        """#52 items 3/4/5. download_single_pano used to read a legacy `<pano_id>.xml` for dims and zoom.
        Its producer was removed in #39 (the cbk?output=xml endpoint died in 2022), but the files are still
        on the store - sampled across dc/columbus-oh/amsterdam/newberg-or, 1,025 of them, of which exactly
        ONE had no .jpg beside it. That one pano is the only case the block could ever run, because the
        "image already exists -> skipped" check returns first.

        The block is gone; dims come from /adminapi/panos and the zoom comes from the probe. This pins that
        a stray .xml cannot change the outcome - including a malformed one, which the deleted code swallowed
        with a bare `except Exception: pass` so it was indistinguishable from no file at all."""
        shard = tmp_path / 'st'
        shard.mkdir()
        (shard / 'stitchPanoAAAAAAAAAAAA.xml').write_text('<not-even-xml')
        stub_probe(monkeypatch, pick_zoom=5)
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED)))

        result = gsv.download_single_pano(str(tmp_path), self.pano_info())

        assert result == DownloadResult.success
        with Image.open(shard / 'stitchPanoAAAAAAAAAAAA.jpg') as image:
            assert image.size == (1024, 512)
            assert gsv._black_fraction(image) == 0.0

    def test_a_wellformed_legacy_xml_cannot_veto_a_pano_google_still_serves(self, tmp_path, monkeypatch):
        """The discriminating half, and the reason deleting the block is a fix rather than a tidy-up.

        A well-formed legacy XML declaring `num_zoom_levels` made the old code trust that zoom over the
        probe, then test-fetch one tile at it - and return DownloadResult.failure if that tile came back
        black. failure is PERMANENT under the #41 ledger: the pano is written downloaded=0 and never
        re-attempted. So a stale 2022 XML could blacklist a pano that Google serves perfectly well today,
        which is precisely the pano this block only ever runs on (an .xml with no .jpg beside it).

        With the block gone the probe answers, finds zoom 5, and the pano downloads at native resolution."""
        shard = tmp_path / 'st'
        shard.mkdir()
        (shard / 'stitchPanoAAAAAAAAAAAA.xml').write_text(
            '<panorama><data_properties num_zoom_levels="3" width="8192" height="4096"/></panorama>')
        stub_probe(monkeypatch, pick_zoom=5)
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED)))

        result = gsv.download_single_pano(str(tmp_path), self.pano_info(width=8192, height=4096))

        assert result == DownloadResult.success
        assert (shard / 'stitchPanoAAAAAAAAAAAA.jpg').is_file()

    def test_degraded_tile_bodies_still_fill_the_whole_frame(self, tmp_path, monkeypatch, caplog):
        """The regression this review caught, end to end: every body arrives at half size (cbk's load-shed
        rendering). The saved pano must still be full-frame imagery at the reported dims, and the run must
        SAY the imagery was degraded - it is a real resolution loss, just not a corruption."""
        stub_probe(monkeypatch, pick_zoom=5)
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1],
                                              jpeg_bytes(RED if tile[0] == 0 else BLUE, (256, 256))))

        with caplog.at_level(logging.WARNING):
            result = gsv.download_single_pano(str(tmp_path), self.pano_info())

        assert result == DownloadResult.success
        with Image.open(tmp_path / 'st' / 'stitchPanoAAAAAAAAAAAA.jpg') as image:
            assert image.size == (1024, 512)
            assert gsv._black_fraction(image) == 0.0
            assert_color(image.getpixel((100, 100)), RED)
            assert_color(image.getpixel((1000, 500)), BLUE)
        assert 'stitchPanoAAAAAAAAAAAA' in caplog.text
        assert '2/2' in caplog.text

    def test_a_mix_of_full_and_degraded_bodies_is_stitched_and_logged(self, tmp_path, monkeypatch, caplog):
        """What production actually sees - some positions full, some degraded, in one fan-out."""
        stub_probe(monkeypatch, pick_zoom=5)
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED, (512, 512))
                                              if tile[0] == 0 else jpeg_bytes(BLUE, (256, 256))))

        with caplog.at_level(logging.WARNING):
            assert gsv.download_single_pano(str(tmp_path), self.pano_info()) == DownloadResult.success

        with Image.open(tmp_path / 'st' / 'stitchPanoAAAAAAAAAAAA.jpg') as image:
            assert image.size == (1024, 512)
            assert gsv._black_fraction(image) == 0.0
            assert_color(image.getpixel((1000, 500)), BLUE)
        assert '1/2' in caplog.text

    def test_full_size_bodies_log_nothing(self, tmp_path, monkeypatch, caplog):
        """Discrimination for the two tests above: the warning must not fire on the healthy path, or it is
        noise the operator learns to ignore."""
        stub_probe(monkeypatch, pick_zoom=5)
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED, (512, 512))))

        with caplog.at_level(logging.WARNING):
            gsv.download_single_pano(str(tmp_path), self.pano_info())

        assert 'degraded' not in caplog.text.lower()

    def test_an_all_blank_grid_fails_instead_of_saving_a_black_pano(self, tmp_path, monkeypatch, caplog):
        """The #44 failure mode itself, driven with REAL out-of-range tile bytes. Google answers an
        out-of-range tile 200 OK with a valid all-black JPEG, so nothing below the stitch can tell that the
        grid was wrong. The stitched frame can, and the pano must fail rather than be ledgered
        downloaded=1 with a black file that is never re-attempted."""
        stub_probe(monkeypatch, pick_zoom=5)
        blank = fixture_bytes('z3_blank_out_of_range.jpg')
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], blank))

        with caplog.at_level(logging.ERROR):
            with pytest.raises(gsv.StitchedPanoMostlyBlackError):
                gsv.download_single_pano(str(tmp_path), self.pano_info())

        shard = tmp_path / 'st'
        assert not (shard / 'stitchPanoAAAAAAAAAAAA.jpg').exists()
        assert list(shard.glob('*.part')) == []
        assert 'stitchPanoAAAAAAAAAAAA' in caplog.text

    def test_failed_tile_fails_the_pano_loudly_and_writes_nothing(self, tmp_path, monkeypatch, caplog):
        """#45: one failed tile must fail the pano with the REAL cause in scrape.log - not a TypeError from
        subscripting the exception object - and must not leave a partial file that the skip-if-exists check
        would treat as done forever. Raising (rather than returning failure) marks the failure transient:
        under #41's retry semantics the pano is re-attempted next run."""
        stub_probe(monkeypatch, pick_zoom=5)
        boom = RuntimeError('tile exploded')
        stub_tiles(monkeypatch,
                   lambda tile: (tile[0], tile[1], jpeg_bytes(RED)) if tile[:2] != (1, 0) else boom)

        with caplog.at_level(logging.ERROR):
            with pytest.raises(RuntimeError, match='tile exploded'):
                gsv.download_single_pano(str(tmp_path), self.pano_info())

        assert '1/2 tiles failed' in caplog.text
        assert 'tile (1, 0)' in caplog.text
        assert 'tile exploded' in caplog.text
        shard = tmp_path / 'st'
        assert not (shard / 'stitchPanoAAAAAAAAAAAA.jpg').exists()
        assert list(shard.glob('*.part')) == []

    def test_existing_file_short_circuits_before_any_probe(self, tmp_path, monkeypatch):
        shard = tmp_path / 'st'
        shard.mkdir()
        (shard / 'stitchPanoAAAAAAAAAAAA.jpg').write_bytes(b'already here')

        def no_network(*args, **kwargs):
            raise AssertionError('an existing pano must not touch the network')

        monkeypatch.setattr(gsv_tiles, '_get_response', no_network)

        assert gsv.download_single_pano(str(tmp_path), self.pano_info()) == DownloadResult.skipped

    def test_unknown_dims_with_no_photometa_raise_before_any_tile_request(self, tmp_path, monkeypatch):
        """#184: this was DownloadResult.failure - a permanent downloaded=0 at zero requests. stub_probe makes
        photometa unavailable, so there is no frame tonight: a transient raise, retried next run."""
        stub_probe(monkeypatch, pick_zoom=5)
        stub_tiles(monkeypatch, lambda tile: pytest.fail('no frame, so no fan-out'))
        pano = {'pano_id': 'stitchPanoAAAAAAAAAAAA', 'width': None, 'height': None}

        with pytest.raises(gsv.FrameUnknownError):
            gsv.download_single_pano(str(tmp_path), pano)

    def test_blank_probes_at_both_zooms_fail_the_pano(self, tmp_path, monkeypatch):
        stub_probe(monkeypatch, pick_zoom=-1)  # every probe zoom comes back blank

        assert gsv.download_single_pano(str(tmp_path), self.pano_info()) == DownloadResult.failure


# --- the extracted seams (#73) --------------------------------------------------------------------------------
#
# download_single_pano was one function: shard dir, skip check, zoom probe, tile fan-out, stitch, atomic save.
# refetch_panos.py needs the middle of that - the imagery - without the skip check and without saving to the
# same path, and it must not become a second stitcher that drifts from the nightly one. So the middle is now
# resolve_zoom_and_dims + fetch_pano_image, and these tests hold both the seams and the composition.

class TestResolveZoomAndDims:
    def pano_info(self, **kw):
        base = {'pano_id': 'stitchPanoAAAAAAAAAAAA', 'width': 1024, 'height': 512}
        base.update(kw)
        return base

    def test_it_reports_the_reported_dims_and_the_zoom_the_probe_found(self, monkeypatch):
        stub_probe(monkeypatch, pick_zoom=5)

        assert gsv.resolve_zoom_and_dims(self.pano_info()) == (1024, 512, 5)

    def test_it_falls_back_to_zoom_3_when_zoom_5_comes_back_blank(self, monkeypatch):
        stub_probe(monkeypatch, pick_zoom=3)

        assert gsv.resolve_zoom_and_dims(self.pano_info()) == (1024, 512, 3)

    def test_blank_at_both_zooms_is_none(self, monkeypatch):
        stub_probe(monkeypatch, pick_zoom=-1)

        assert gsv.resolve_zoom_and_dims(self.pano_info()) is None

    def test_missing_dims_are_none_without_spending_a_request(self, monkeypatch):
        """The dims check is deliberately before the session is opened. refetch_panos.py leans on this: it
        walks a store of ~10^5 panos and must not pay two requests to learn a row was unusable."""
        def no_network(*args, **kwargs):
            raise AssertionError('a pano with no dims must not touch the network')

        monkeypatch.setattr(gsv_tiles, '_get_response', no_network)

        assert gsv.resolve_zoom_and_dims(self.pano_info(width=None, height=None)) is None

    def test_string_dims_are_coerced(self, monkeypatch):
        """/adminapi/panos and a hand-made CSV both hand these over as strings often enough."""
        stub_probe(monkeypatch, pick_zoom=5)

        assert gsv.resolve_zoom_and_dims(self.pano_info(width='1024', height='512')) == (1024, 512, 5)


class TestFetchPanoImage:
    def test_it_returns_the_frame_at_the_reported_dims_with_nothing_undersized(self, monkeypatch):
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED)))

        stitched = gsv.fetch_pano_image('stitchPanoAAAAAAAAAAAA', 1024, 512, 1)

        assert stitched.image.size == (1024, 512)
        assert stitched.undersized_tiles == 0
        assert stitched.upscaled is False

    def test_it_counts_undersized_bodies_without_failing_the_pano(self, monkeypatch):
        """The `fover` tripwire (#73). A half-size body is the same cell at half scale, so the stitch is
        still correct - the count is what tells a caller the imagery is softer than its dims advertise, and
        it is the gate refetch_panos.py refuses to swap on."""
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1],
                                              jpeg_bytes(RED, (256, 256) if tile[1] == 0 else (512, 512))))

        stitched = gsv.fetch_pano_image('stitchPanoAAAAAAAAAAAA', 1024, 512, 1)

        assert stitched.undersized_tiles == 2      # the whole top row of a 2x1 grid
        assert stitched.image.size == (1024, 512)

    def test_upscaled_is_set_when_the_grid_cannot_cover_the_reported_frame(self, monkeypatch):
        """The same predicate log.csv column 8 reports, and the second gate refetch_panos.py refuses on:
        replacing a full-resolution stored pano with an upscaled zoom-3 stitch would be a 4x downgrade."""
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes(RED)))

        stitched = gsv.fetch_pano_image('stitchPanoAAAAAAAAAAAA', 16384, 8192, 3)

        assert stitched.upscaled is True
        assert stitched.image.size == (16384, 8192)

    def test_a_failed_tile_raises_rather_than_returning_a_partial_frame(self, monkeypatch):
        boom = aiohttp.ClientError('tile exploded')
        stub_tiles(monkeypatch,
                   lambda tile: (tile[0], tile[1], jpeg_bytes(RED)) if tile[0] == 0 else boom)

        with pytest.raises(aiohttp.ClientError):
            gsv.fetch_pano_image('stitchPanoAAAAAAAAAAAA', 1024, 512, 1)

    def test_a_mostly_black_stitch_raises(self, monkeypatch):
        stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], jpeg_bytes((0, 0, 0))))

        with pytest.raises(gsv.StitchedPanoMostlyBlackError):
            gsv.fetch_pano_image('stitchPanoAAAAAAAAAAAA', 1024, 512, 1)


class TestDownloadSinglePanoComposesTheSeams:
    """download_single_pano must stay a composition of the two seams, not a parallel copy of them.

    If it is ever re-inlined, refetch_panos.py keeps working against the seams while the nightly run drifts
    away from them - and the drift would be invisible, because both would still produce a plausible JPEG at
    the reported dims. That is the #73 failure mode exactly, one level up.

    Since #74 the nightly side composes resolve_frame (which also says whether Google's levels admit the frame)
    while refetch_panos.py composes resolve_zoom_and_dims, a wrapper over it; tests/test_gsv_photometa_zoom.py
    holds the wrapper and the refusal.
    """

    def test_it_calls_both_seams_and_saves_what_the_second_returned(self, tmp_path, monkeypatch):
        calls = {}
        frame = Image.new('RGB', (1024, 512), RED)

        def fake_resolve(pano_info):
            calls['resolve'] = pano_info['pano_id']
            return gsv.ResolvedFrame(1024, 512, 5, True, (1024, 512), 'photometa')

        def fake_fetch(pano_id, width, height, zoom):
            calls['fetch'] = (pano_id, width, height, zoom)
            return gsv.StitchedPano(frame, 0, False)

        monkeypatch.setattr(gsv, 'resolve_frame', fake_resolve)
        monkeypatch.setattr(gsv, 'fetch_pano_image', fake_fetch)

        result = gsv.download_single_pano(str(tmp_path), {'pano_id': 'stitchPanoAAAAAAAAAAAA',
                                                          'width': 1024, 'height': 512})

        assert result == DownloadResult.success
        assert calls['resolve'] == 'stitchPanoAAAAAAAAAAAA'
        assert calls['fetch'] == ('stitchPanoAAAAAAAAAAAA', 1024, 512, 5)
        with Image.open(tmp_path / 'st' / 'stitchPanoAAAAAAAAAAAA.jpg') as saved:
            assert saved.size == (1024, 512)

    def test_a_none_from_the_probe_seam_is_the_permanent_failure_verdict(self, tmp_path, monkeypatch):
        monkeypatch.setattr(gsv, 'resolve_frame', lambda pano_info: None)

        def never(*args, **kwargs):
            raise AssertionError('no imagery means no tile fan-out')

        monkeypatch.setattr(gsv, 'fetch_pano_image', never)

        assert gsv.download_single_pano(str(tmp_path), {'pano_id': 'stitchPanoAAAAAAAAAAAA',
                                                        'width': 1024, 'height': 512}) == DownloadResult.failure

    def test_upscaled_from_the_fetch_seam_becomes_fallback_success(self, tmp_path, monkeypatch):
        # A probe-arm frame, so the frame check is stubbed too: unstubbed it went to the LIVE cbk endpoint
        # and passed only because Google answers a made-up pano id with black tiles - which since #181 is a
        # refusal (the grid's own last column is black).
        monkeypatch.setattr(gsv, 'resolve_frame',
                            lambda pano_info: gsv.ResolvedFrame(1024, 512, 3, True, None, 'probe'))
        monkeypatch.setattr(gsv, 'frame_covers_pano', lambda *a: True)
        monkeypatch.setattr(gsv, 'fetch_pano_image',
                            lambda *a: gsv.StitchedPano(Image.new('RGB', (1024, 512), RED), 0, True))

        assert gsv.download_single_pano(str(tmp_path), {'pano_id': 'stitchPanoAAAAAAAAAAAA',
                                                        'width': 1024, 'height': 512}) \
            == DownloadResult.fallback_success


class TestFrameCoversPano:
    """The frame probe refetch_panos.py leans on: does the grid we are about to request cover everything
    Google serves for this pano?

    The nightly downloader never needs this - it sizes the grid from Google's own current number. A repair
    pass sizes it from a stored file, and part of the store was stitched at the downloader's own 13312x6656
    non-Seattle default before 2022-03 (#274), smaller than the pano Google holds (a pano's frame does not
    change, #217).
    Fetching the smaller grid then returns the top-left corner of the larger pano at the smaller pano's
    exact dimensions: no undersized tile, no black, nothing downstream can see it.
    """

    # The last in-grid tile on the middle row of a 26x13 grid: imagery there is what a pano that IS this frame
    # answers, and what every "covers" case below must serve (#181 Part 1).
    IN_GRID_13312 = (25, 6)

    def probe_responses(self, monkeypatch, imagery_at=(), body_at=None):
        """Answer probe requests with imagery at the listed (x, y) and Google's all-black otherwise.
        `body_at` maps (x, y) to exact bytes, overriding both."""
        asked = []

        def fake_get_response(url, session, stream=False):
            x = int(url.split('&x=')[1].split('&')[0])
            y = int(url.split('&y=')[1].split('&')[0])
            asked.append((x, y))
            if body_at and (x, y) in body_at:
                return BytesIO(body_at[(x, y)])
            color = RED if (x, y) in imagery_at else (0, 0, 0)
            return BytesIO(jpeg_bytes(color, (16, 16)))

        monkeypatch.setattr(gsv_tiles, '_get_response', fake_get_response)
        return asked

    def test_a_grid_whose_edges_are_blank_covers_the_pano(self, monkeypatch):
        """One column past 26 and one row past 13 are the two positions that discriminate. The column probe
        is taken on the MIDDLE row, not row 0: the probe reads exact-zero luma as "out of range", so if the
        pano has grown, the tile past the right edge is real imagery that must not be uniformly black. Row 0
        is the zenith cap, the one strip of a panorama where it can be. A probe at (26, 0) would pass a
        grown pano with a black zenith straight through to a cropped swap. The third request, the last
        in-grid tile on the same row, is #181's: it must have imagery."""
        asked = self.probe_responses(monkeypatch, imagery_at=[self.IN_GRID_13312])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is True
        assert asked == [(26, 6), (0, 13), (25, 6)]

    def test_a_black_last_in_grid_tile_means_google_serves_the_pano_smaller(self, monkeypatch):
        """#181 Part 1: 16384x8192 asked of a pano Google serves at 13312x6656. Everything past a 32x16 grid is
        black, so the two past-the-grid tiles pass it - and the stitch would be ~34% black, under
        STITCH_MAX_BLACK_FRACTION, saved and ledgered downloaded=1. (31, 8) is past Google's 26 columns.
        Not a False: False means "Google serves it larger", which refetch_panos ledgers as frame_grew. This is
        the opposite mismatch and is refused the way photometa refuses it, transiently."""
        imagery = [(x, y) for x in range(26) for y in range(13)]       # Google's real 26x13 grid
        asked = self.probe_responses(monkeypatch, imagery_at=imagery)

        with pytest.raises(gsv.FrameDisagreementError) as refused:
            gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 16384, 8192, 5)

        assert asked == [(32, 8), (0, 16), (31, 8)]
        message = str(refused.value)
        assert message.startswith('frame disagreement'), 'what scrape.log is grepped for'
        assert '16384x8192' in message and 'smaller' in message and '(31, 8)' in message

    def test_the_in_grid_tile_is_the_last_column_on_the_middle_row(self, monkeypatch):
        """Discrimination for the position: imagery everywhere in the grid EXCEPT the one tile asked about.
        Row 0 (the zenith, where a real black tile is plausible) or column 0 (always imagery when the probe
        answered) would pass this frame."""
        imagery = [(x, y) for x in range(26) for y in range(13) if (x, y) != self.IN_GRID_13312]
        self.probe_responses(monkeypatch, imagery_at=imagery)

        with pytest.raises(gsv.FrameDisagreementError):
            gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5)

    def test_a_grown_pano_is_still_false_and_never_reaches_the_in_grid_tile(self, monkeypatch):
        """The two directions stay apart: imagery past the grid is "larger" (False, as before #181), decided
        before the in-grid request is spent, so frame_grew still costs refetch two requests."""
        asked = self.probe_responses(monkeypatch, imagery_at=[(26, 6), (0, 13), self.IN_GRID_13312])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is False
        assert asked == [(26, 6)]

    def test_the_in_grid_tile_uses_the_exact_black_rule_on_real_bytes(self, monkeypatch):
        """The in-grid tile is judged by the same exact-black rule as the two past the grid and as the probe -
        CBK's pinned semantics (tests/test_gsv_tile_contract.py), on its committed bytes. The genuine
        out-of-range body there refuses; a genuine black-PADDED edge tile, mostly black but not exactly, and
        a near-black (1, 1, 1) tile both pass - this is not a black-fraction threshold."""
        blank = fixture_bytes('z3_blank_out_of_range.jpg')
        for body, covers in ((blank, False), (fixture_bytes('z3_edge_bottom.jpg'), True),
                             (jpeg_bytes((1, 1, 1), (16, 16)), True)):
            self.probe_responses(monkeypatch, body_at={(26, 6): blank, (0, 13): blank,
                                                       self.IN_GRID_13312: body})
            if covers:
                assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is True
            else:
                with pytest.raises(gsv.FrameDisagreementError):
                    gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5)

    def test_one_exact_black_rule(self):
        """The probe, the two past-the-grid tiles and the in-grid tile read blackness through one helper, so
        the three cannot drift apart. Exact zero luma, nothing looser."""
        assert gsv._is_exactly_black(Image.open(BytesIO(fixture_bytes('z3_blank_out_of_range.jpg'))))
        assert not gsv._is_exactly_black(Image.open(BytesIO(fixture_bytes('z3_edge_bottom.jpg'))))
        assert not gsv._is_exactly_black(Image.new('RGB', (16, 16), (1, 1, 1)))
        assert gsv._is_exactly_black(Image.new('RGB', (16, 16), (0, 0, 0)))

    def test_imagery_one_column_past_the_grid_means_the_pano_is_wider(self, monkeypatch):
        self.probe_responses(monkeypatch, imagery_at=[(26, 6)])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is False

    def test_imagery_one_row_past_the_grid_means_the_pano_is_taller(self, monkeypatch):
        self.probe_responses(monkeypatch, imagery_at=[(0, 13)])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is False

    def test_it_stops_at_the_first_disagreement(self, monkeypatch):
        asked = self.probe_responses(monkeypatch, imagery_at=[(26, 6), (0, 13)])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is False
        assert asked == [(26, 6)]

    def test_a_black_zenith_past_the_grid_is_not_where_the_probe_looks(self, monkeypatch):
        """The failure direction the middle-row choice exists for. A grown pano whose zenith cap decodes to
        exact black at (26, 0) but carries imagery on its horizon rows must still be caught - a probe on row
        0 would read that pano as covered and the fetch would save its top-left 81% over the original."""
        self.probe_responses(monkeypatch, imagery_at=[(26, 1), (26, 2), (26, 3), (26, 4), (26, 5), (26, 6),
                                                      (26, 7), (26, 8), (26, 9), (26, 10), (26, 11),
                                                      (26, 12), (0, 13)])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is False

    def test_a_full_16384_frame_probes_its_own_edges(self, monkeypatch):
        """Discrimination: the probe positions must come from the frame asked about, not be constants.
        A 32x16 grid is exactly the case where a 26x13 answer would be a crop."""
        asked = self.probe_responses(monkeypatch, imagery_at=[(31, 8)])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 16384, 8192, 5) is True
        assert asked == [(32, 8), (0, 16), (31, 8)]

    def test_it_probes_the_zoom_it_was_given(self, monkeypatch):
        """At zoom 3 a 13312x6656 pano is served at 3328x1664, i.e. a 7x4 grid, so the edges that
        discriminate are somewhere else entirely - the probe has to come from _tile_grid, not from the
        full-size grid with the zoom ignored."""
        asked = self.probe_responses(monkeypatch, imagery_at=[(6, 2)])

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 3) is True
        assert asked == [(7, 2), (0, 4), (6, 2)]

    def test_it_reports_the_real_out_of_range_body_as_blank(self, monkeypatch):
        """Against the committed bytes of a genuine out-of-range CBK response, rather than a synthesised
        black square - the whole probe rests on what Google actually answers there."""
        blank = fixture_bytes('z3_blank_out_of_range.jpg')
        self.probe_responses(monkeypatch, imagery_at=[self.IN_GRID_13312], body_at={(26, 6): blank, (0, 13): blank})

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is True

    def test_a_real_edge_tile_is_not_mistaken_for_out_of_range(self, monkeypatch):
        """The other direction, and the one that would make the probe useless: a genuine bottom-edge tile
        is black-PADDED but not black, so it must read as imagery."""
        edge = fixture_bytes('z3_edge_bottom.jpg')

        monkeypatch.setattr(gsv_tiles, '_get_response', lambda url, session, stream=False: BytesIO(edge))

        assert gsv.frame_covers_pano('stitchPanoAAAAAAAAAAAA', 13312, 6656, 5) is False

class TestTheTileFanOutContract:
    """`_download_tiles` itself - the aiohttp session and gather that every stitch runs through.

    Everything else in this file stubs it out, so its own three promises had nothing holding them: the
    concurrency cap comes from config, failures arrive as objects rather than propagating, and results stay
    in the order they were asked for. The last two are what `_partition_tile_results` is built on (#45), and
    the first is the only thing bounding how hard the fleet hits Google.
    """

    @pytest.fixture
    def fake_aiohttp(self, monkeypatch):
        """Stand-ins for TCPConnector and ClientSession that record their construction and open no socket."""
        built = {}

        class FakeConnector:
            def __init__(self, limit=None):
                built['limit'] = limit
                built['connector_built'] = self

        class FakeClientSession:
            def __init__(self, raise_for_status=None, connector=None):
                built['raise_for_status'] = raise_for_status
                built['connector'] = connector

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(gsv_tiles.aiohttp, 'TCPConnector', FakeConnector)
        monkeypatch.setattr(gsv_tiles.aiohttp, 'ClientSession', FakeClientSession)
        return built

    @staticmethod
    def stub_tile_fetch(monkeypatch, outcomes):
        """Answer each (x, y, url) from `outcomes`, keyed by x. An Exception value is raised, not returned.

        _download_tile is patched, not _fetch_tile: the backoff wrapper is built at import time and closed
        over the original function, so patching _fetch_tile would leave the real one running (and retrying).
        """
        async def fake_download_tile(session, tile):
            x, y, _url = tile
            outcome = outcomes[x]
            if isinstance(outcome, Exception):
                raise outcome
            return (x, y, outcome)

        monkeypatch.setattr(gsv_tiles, '_download_tile', fake_download_tile)

    def tiles(self, count):
        return [(x, 0, 'https://example.invalid/tile?x=%d' % x) for x in range(count)]

    def test_the_connector_carries_the_configured_concurrency_cap(self, monkeypatch, fake_aiohttp):
        """The fan-out reads gsv_tiles.CONCURRENCY at call time (configured from config.thread_count when gsv
        is imported, #222 step 2), so that is the patch point - patching config.thread_count changes nothing."""
        monkeypatch.setattr(gsv_tiles, 'CONCURRENCY', 3)
        self.stub_tile_fetch(monkeypatch, {0: b'a', 1: b'b'})

        asyncio.run(gsv._download_tiles(self.tiles(2)))

        assert fake_aiohttp['limit'] == 3
        assert fake_aiohttp['raise_for_status'] is True
        # The capped connector is the one the session actually got - built and then not passed would leave
        # the fan-out running on aiohttp's default limit of 100.
        assert fake_aiohttp['connector'] is fake_aiohttp['connector_built']

    def test_results_come_back_in_the_order_they_were_requested(self, monkeypatch, fake_aiohttp):
        """_partition_tile_results zips the request list against this one, so position is what pairs a
        failure with its grid cell. A successful tile carries its own (x, y) and would still paste in the
        right place, but a failed one would be reported at another cell's coordinates - and those
        coordinates are the whole content of the scrape.log line an operator has to act on.

        asyncio.gather promises this; the test is here because _download_tiles is free to stop using it.
        """
        self.stub_tile_fetch(monkeypatch, {0: b'zero', 1: b'one', 2: b'two'})

        results = asyncio.run(gsv._download_tiles(self.tiles(3)))

        assert results == [(0, 0, b'zero'), (1, 0, b'one'), (2, 0, b'two')]

    def test_a_failing_tile_arrives_as_an_object_and_the_rest_survive(self, monkeypatch, fake_aiohttp):
        """The #45 invariant, at its own seam. One tile raising must not abort the gather: 511 good tiles
        would be discarded and the pano retried in full, every night, for one bad cell.
        """
        boom = aiohttp.ClientError('tile 1 died')
        self.stub_tile_fetch(monkeypatch, {0: b'zero', 1: boom, 2: b'two'})
        tiles = self.tiles(3)

        results = asyncio.run(gsv._download_tiles(tiles))

        assert results[0] == (0, 0, b'zero')
        assert results[2] == (2, 0, b'two')
        assert results[1] is boom, 'the exception must be a value in the list, not raised'

        # ... and the partitioner downstream reads it as a failure at the right cell rather than as a tile.
        ok, failed = gsv._partition_tile_results(tiles, results)
        assert [x for x, _y, _data in ok] == [0, 2]
        assert failed == [((1, 0), boom)]


class TestARefusedTileAbandonsThePano:
    """#162: one refused tile ends the pano's fan-out, and the pano leaves no log line of its own.

    Driven through the REAL fan-out (_download_tiles, the backoff wrapper, _fetch_tile) with only aiohttp's
    session and connector replaced, because what is under test is how many requests leave the box: at
    CONCURRENCY 8, a 512-tile pano whose every tile answers 429 must stop at the 8 already in flight.
    """

    @pytest.fixture
    def fake_aiohttp(self, monkeypatch):
        """Install a session factory; the test sets `holder['session']` to the _StatusSession it wants."""
        holder = {}

        class FakeConnector:
            def __init__(self, limit=None):
                holder['limit'] = limit

        class FakeClientSession:
            def __init__(self, raise_for_status=None, connector=None):
                pass

            async def __aenter__(self):
                return holder['session']

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(gsv_tiles.aiohttp, 'TCPConnector', FakeConnector)
        monkeypatch.setattr(gsv_tiles.aiohttp, 'ClientSession', FakeClientSession)
        monkeypatch.setattr(gsv_tiles, 'CONCURRENCY', 8)
        return holder

    def test_a_429_abandons_the_rest_of_the_fan_out(self, fake_aiohttp):
        session = fake_aiohttp['session'] = _StatusSession(429, await_first=True)

        with pytest.raises(gsv.TilePushbackError) as excinfo:
            gsv.fetch_pano_image('refusedPanoAAAAAAAAAAA', 16384, 8192, 5)

        assert session.requests == 8, 'only the requests already in flight may leave the box'
        message = str(excinfo.value)
        assert 'HTTP 429' in message and 'tile (' in message and '8 of 512' in message

    def test_the_refused_pano_logs_nothing_itself(self, fake_aiohttp, caplog):
        """The image loop writes the one line a refused pano gets; this layer adding one more is how 5,120
        became 5,121 rather than 1. (asyncio's own loop-construction DEBUG line is not ours.)"""
        fake_aiohttp['session'] = _StatusSession(429, await_first=True)

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(gsv.TilePushbackError):
                gsv.fetch_pano_image('refusedPanoAAAAAAAAAAA', 16384, 8192, 5)

        assert [r.getMessage() for r in caplog.records if r.name != 'asyncio'] == []

    def test_a_healthy_fan_out_makes_every_request_and_stitches(self, fake_aiohttp):
        """The discrimination for the abandonment: nothing refused, nothing abandoned."""
        body = jpeg_bytes(RED)
        session = fake_aiohttp['session'] = _StatusSession(
            await_first=True, answer=lambda url, attempt: _FakeResponse({'Content-Type': 'image/jpeg'}, body))

        stitched = gsv.fetch_pano_image('healthyPanoAAAAAAAAAAA', 1024, 512, 1)

        assert session.requests == 2
        assert stitched.image.size == (1024, 512)

    def test_a_tile_that_needed_a_retry_is_one_info_line(self, monkeypatch, fake_aiohttp, caplog):
        """backoff no longer logs, so a pano that succeeded only after retries says so once - the earliest
        sign of trouble that is not yet a failure."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        body = jpeg_bytes(RED)

        def answer(url, attempt):
            if '&x=0&' in url and attempt == 1:
                return 503
            return _FakeResponse({'Content-Type': 'image/jpeg'}, body)

        session = fake_aiohttp['session'] = _StatusSession(await_first=True, answer=answer)

        with caplog.at_level(logging.DEBUG):
            gsv.fetch_pano_image('retriedPanoAAAAAAAAAAA', 1024, 512, 1)

        assert session.requests == 3
        lines = [r.getMessage() for r in caplog.records if r.name != 'asyncio']
        assert lines == ['IMAGEDOWNLOAD: pano retriedPanoAAAAAAAAAAA: stitched after 1 tile retries']
        assert caplog.records[-1].levelno == logging.INFO

    def test_a_failed_pano_line_carries_the_retry_count(self, monkeypatch, fake_aiohttp, caplog):
        """An ordinary failure keeps its one ERROR line, now saying how much retrying it cost."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        fake_aiohttp['session'] = _StatusSession(503)

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(aiohttp.ClientResponseError):
                gsv.fetch_pano_image('failingPanoAAAAAAAAAAA', 1024, 512, 1)

        lines = [r.getMessage() for r in caplog.records if r.name != 'asyncio']
        assert len(lines) == 1
        assert '2/2 tiles failed' in lines[0]
        assert 'after %d tile retries' % (2 * (gsv.TILE_MAX_TRIES - 1)) in lines[0]

    def test_a_refusal_is_found_behind_an_earlier_ordinary_failure(self, monkeypatch, fake_aiohttp, caplog):
        """Push-back that starts in a mildly degraded fan-out (#172 tests review 2, mutant G18). Tile (0, 0)
        503s once; before its retry, tile (5, 0) is refused, so the retry is abandoned - and an abandoned
        tile sorts FIRST in grid order. Reading only the first failed cell would book the pano as an
        ordinary failure with an ERROR line, and the breaker would never count it."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        body = jpeg_bytes(RED)

        def answer(url, attempt):
            if '&x=0&y=0&' in url and attempt == 1:
                return 503
            if '&x=5&y=0&' in url:
                return 429
            return _FakeResponse({'Content-Type': 'image/jpeg'}, body)

        fake_aiohttp['session'] = _StatusSession(await_first=True, answer=answer)

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(gsv.TilePushbackError) as excinfo:
                gsv.fetch_pano_image('mixedPanoAAAAAAAAAAAAA', 4096, 2048, 3)

        assert (excinfo.value.x, excinfo.value.y) == (5, 0)
        assert gsv.pushback_reason(excinfo.value) == 'HTTP 429'
        assert [r.getMessage() for r in caplog.records if r.name != 'asyncio'] == [], \
            'a refused pano owns no line of its own, however its fan-out also failed'

    @pytest.mark.parametrize('failing', [pytest.param('&x=7&y=3&', id='last-tile'),
                                         pytest.param('&x=0&y=0&', id='first-tile')])
    def test_time_queued_for_a_slot_does_not_spend_a_tiles_retry_budget(self, monkeypatch, fake_aiohttp, failing):
        """#172 review (ops 2). All tile tasks start at t=0 and queue for a slot, so a retry budget measured
        from task start was spent by the queue: on a slow fan-out the late tiles lost their retries exactly
        when they mattered, and one 5xx twice on a late tile failed a whole pano. Scaled down: 32 tiles one at a
        time at 30 ms each put the last tile's first request ~1 s in, against a 0.5 s budget it then needs two
        retries of.

        The first-tile variant is the final review's MINOR 1: excluding only the wait before a tile's FIRST
        request moved the failure from late tiles to early ones, because each retry queues for a slot again,
        behind every tile not yet started (~0.9 s here), and that wait was still inside the budget. Every slot
        wait is excluded now, on retries too.

        Every acquisition waits a measurable 20 ms (_slow_slots), so no slot wait is ever exactly 0.0. Without
        it the first tile's first wait IS 0.0 on Windows, whose monotonic clock ticks every 15.6 ms, and an
        implementation counting only "while slot_wait == 0" passed there (#172 verification, MINOR 2)."""
        monkeypatch.setattr(gsv_tiles, 'CONCURRENCY', 1)
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_SECONDS', 0.5)
        _slow_slots(monkeypatch)
        body = jpeg_bytes(RED)

        def answer(url, attempt):
            if failing in url and attempt <= 2:
                return 503
            return _FakeResponse({'Content-Type': 'image/jpeg'}, body)

        session = fake_aiohttp['session'] = _StatusSession(answer=answer, delay=0.03)

        stitched = gsv.fetch_pano_image('queuedPanoAAAAAAAAAAAA', 4096, 2048, 3)

        assert session.requests == 32 + 2, 'the failing tile kept both of its retries'
        assert stitched.image.size == (4096, 2048)

    def test_the_budget_still_stops_a_tile_that_keeps_failing(self, monkeypatch, fake_aiohttp):
        """The other half: time spent retrying, as opposed to queueing, is still bounded. Every answer takes
        30 ms against a 0.1 s budget, so the tile stops after a handful of tries, well short of TILE_MAX_TRIES."""
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_SECONDS', 0.1)
        session = fake_aiohttp['session'] = _StatusSession(503, delay=0.03)

        with pytest.raises(aiohttp.ClientResponseError):
            gsv.fetch_pano_image('failingPanoAAAAAAAAAAA', 512, 256, 0)

        assert 2 <= session.requests < gsv.TILE_MAX_TRIES

    def test_the_budget_still_stops_a_queued_tile_that_keeps_failing(self, monkeypatch, fake_aiohttp):
        """The same bound for a tile that QUEUED (#172 verification, MINOR 1). With one tile and no queue,
        slot_wait is 0 and any over-exclusion is invisible: counting each wait twice passed the whole suite,
        and would give every queued, persistently failing tile TILE_MAX_TRIES tries in a 5xx storm. Here the
        last of 32 tiles queues ~0.9 s before its first request and then always 503s at 30 ms an answer
        against a 0.1 s budget, so only its own ~0.1 s of retrying may count."""
        monkeypatch.setattr(gsv_tiles, 'CONCURRENCY', 1)
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_WAIT', 0)
        monkeypatch.setattr(gsv_tiles, 'TILE_RETRY_MAX_SECONDS', 0.1)
        body = jpeg_bytes(RED)

        def answer(url, attempt):
            if '&x=7&y=3&' in url:
                return 503
            return _FakeResponse({'Content-Type': 'image/jpeg'}, body)

        session = fake_aiohttp['session'] = _StatusSession(answer=answer, delay=0.03)

        with pytest.raises(aiohttp.ClientResponseError):
            gsv.fetch_pano_image('queuedFailPanoAAAAAAAA', 4096, 2048, 3)

        tries = session.requests - 31
        assert 2 <= tries < gsv.TILE_MAX_TRIES - 3, 'the queue must not buy the failing tile extra retries'

    def test_the_fan_out_state_does_not_outlive_the_pano(self, fake_aiohttp):
        fake_aiohttp['session'] = _StatusSession(429, await_first=True)
        with pytest.raises(gsv.TilePushbackError):
            gsv.fetch_pano_image('refusedPanoAAAAAAAAAAA', 16384, 8192, 5)
        assert gsv._TILE_FANOUT.get() is None

        body = jpeg_bytes(RED)
        fake_aiohttp['session'] = _StatusSession(
            answer=lambda url, attempt: _FakeResponse({'Content-Type': 'image/jpeg'}, body))
        gsv.fetch_pano_image('healthyPanoAAAAAAAAAAA', 1024, 512, 1)
        assert gsv._TILE_FANOUT.get() is None


def probe_retry_error(status_code):
    """The RetryError the zoom probe's urllib3 policy raises when every retry met `status_code`."""
    from urllib3.exceptions import MaxRetryError, ResponseError
    return requests.exceptions.RetryError(MaxRetryError(
        None, 'https://maps.google.com/cbk', ResponseError(ResponseError.SPECIFIC_ERROR.format(
            status_code=status_code))))


def probe_retry_error_at(url, status_code=503, host='www.google.com'):
    """The RetryError requests raises when the probe's redirect ended on `url` and urllib3 gave up there."""
    from urllib3.exceptions import MaxRetryError, ResponseError
    from urllib3 import HTTPSConnectionPool
    return requests.exceptions.RetryError(MaxRetryError(
        HTTPSConnectionPool(host), url, ResponseError(ResponseError.SPECIFIC_ERROR.format(
            status_code=status_code))))


def probe_http_error(status_code, url='https://maps.google.com/cbk?output=tile&zoom=3', history=()):
    """The HTTPError _get_response raises for a non-200 probe (#166), carrying the Response it closed."""
    response = requests.Response()
    response.status_code = status_code
    response.url = url
    response.history = list(history)
    return requests.HTTPError('cbk probe answered %s, not 200: %s' % (status_code, url), response=response)


def redirect_hop(location, url='https://maps.google.com/cbk?output=tile&zoom=3'):
    """One entry of requests' Response.history: the 302 the Session followed on the way to the landing."""
    hop = requests.Response()
    hop.status_code = 302
    hop.url = url
    hop.headers = CaseInsensitiveDict({'Location': location})
    return hop


class TestPushbackReason:
    """gsv.pushback_reason: what the image loop's breaker counts (#162, plan D2).

    Push-back is Google's own refusal, never this box's network: a timeout or a reset is weather and must
    not latch the fleet. A probe RetryError counts only when it carries 429 or 403 - a 5xx storm exhausting
    urllib3's policy is Google being ill, not Google refusing us, and the breaker now writes a FLEET-wide
    latch, so reading it as a refusal would stand every city's depth down for six hours over an outage.
    """

    @pytest.mark.parametrize('error, reason', [
        (gsv.TilePushbackError(429, 0, 0), 'HTTP 429'),
        (gsv.TilePushbackError(403, 5, 2), 'HTTP 403'),
        (gsv.TilePushbackError(200, 0, 0, landing_url='https://www.google.com/sorry/index'), 'interstitial'),
        (probe_retry_error(429), 'HTTP 429'),
        (probe_retry_error(403), 'HTTP 403'),
        (probe_retry_error(503), None),
        (probe_retry_error(500), None),
        (requests.exceptions.RetryError('no status in this one'), None),
        # An interstitial landing is the refusal whatever status it wears - D1's third push-back shape - so
        # a 5xx RetryError that ended on one is NOT the amendment's weather. The URL is the evidence.
        (probe_retry_error_at('/sorry/index?continue=x'), 'interstitial'),
        (probe_retry_error_at('/ml?continue=x', host='consent.google.com'), 'interstitial'),
        (probe_retry_error_at('/cbk?output=tile&zoom=3', host='maps.google.com'), None),
        # After #166 a probe answered anything but 200 raises HTTPError carrying its Response. 403 is not in
        # the retry policy's forcelist, so this is the ONLY shape a probe 403 arrives in; 429 normally
        # exhausts the policy into a RetryError, but reads the same way if it ever lands here.
        (probe_http_error(403), 'HTTP 403'),
        (probe_http_error(429), 'HTTP 429'),
        (probe_http_error(404), None),
        (probe_http_error(410), None),
        (probe_http_error(503), None),
        (probe_http_error(206), None),
        (requests.HTTPError('no response attached'), None),
        (probe_http_error(503, url='https://www.google.com/sorry/index?continue=x'), 'interstitial'),
        (probe_http_error(200, url='https://consent.google.com/ml?continue=x'), 'interstitial'),
        (probe_http_error(404, history=[redirect_hop('https://www.google.com/sorry/index')]), 'interstitial'),
        (probe_http_error(404, history=[redirect_hop('https://maps.google.com/cbk?b')]), None),
        (asyncio.TimeoutError(), None),
        (aiohttp.ClientConnectionError('reset'), None),
        (requests.exceptions.ConnectionError('dns'), None),
        (aiohttp.ClientResponseError(None, (), status=404), None),
        (aiohttp.ClientResponseError(None, (), status=503), None),
        (aiohttp.ClientResponseError(None, (), status=429), None),   # never reaches here raw; not ours to read
        (gsv.StitchedPanoMostlyBlackError('black'), None),
        (gsv._TileAbandonedError('abandoned'), None),
        # A frame refusal is about the pano, not the host (#74): transient, never Google refusing us.
        (gsv.FrameDisagreementError('pano x: frame disagreement: levels do not admit 13312x6656'), None),
        (OSError('disk full'), None),
        (ValueError('bug'), None),
    ])
    def test_the_table(self, error, reason):
        assert gsv.pushback_reason(error) == reason


class TestTheImagePhasesLatchHelpers:
    """fresh_block_latch_hours and record_google_refusal (#162), below the image loop that calls them."""

    def write_latch(self, path, hours_ago):
        path.write_text(repr(time.time() - hours_ago * 3600.0))

    @pytest.mark.parametrize('hours_ago, fresh', [(5.9, True), (6.1, False)])
    def test_freshness_ends_at_the_depth_phases_six_hours(self, tmp_path, hours_ago, fresh):
        """The boundary, not just 0.5 h and 7 h: probation must end when the depth stand-down does."""
        latch = tmp_path / 'latch'
        self.write_latch(latch, hours_ago)

        age = gsv.fresh_block_latch_hours(str(latch))

        assert (age is not None) is fresh
        if fresh:
            assert age == pytest.approx(hours_ago, abs=0.01)

    def test_record_google_refusal_never_raises_even_if_the_forfeit_does(self, tmp_path, monkeypatch, caplog):
        """The backstop for the invariant: the run has already been refused, and losing the log.csv row over
        the pace bookkeeping would be the wrong trade. The latch is written first and still counts."""
        def boom(self):
            raise RuntimeError('pace file exploded')

        monkeypatch.setattr(gsv.DepthPacer, 'forfeit', boom)
        latch = tmp_path / 'latch'

        with caplog.at_level(logging.ERROR):
            written = gsv.record_google_refusal(str(latch), str(tmp_path / 'pace'))

        assert written is True and latch.exists()
        assert any('could not forfeit the depth pace' in r.getMessage() for r in caplog.records)

    def test_record_google_refusal_reports_a_latch_it_could_not_write(self, tmp_path):
        assert gsv.record_google_refusal(str(tmp_path / 'missing' / 'latch'), str(tmp_path / 'pace')) is False


class TestAnEmptyFanOutStillHasACellSize:

    def test_no_tiles_yields_the_nominal_tile_size(self):
        """`max()` over an empty sequence raises, which would turn a zero-tile fan-out from "mostly black,
        refused by the black guard" into an unexplained ValueError with no pano id attached."""
        assert gsv._stitch_cell_size([]) == (gsv.TILE_SIZE, gsv.TILE_SIZE)


class TestRequestSessionCannotHangForever:
    """The image path's session, which the zoom probes ride on (#65 item 5).

    `requests` applies NO default timeout, so a hung connection here stalls a nightly cron run
    indefinitely - not for a long time, forever. The depth phase fixed exactly this hazard for itself with
    _TimeoutHTTPAdapter; the image path never got it, even though the zoom probe runs once per pano
    (~183k times a night on Seattle alone).

    The tile fan-out is not exposed the same way - aiohttp's ClientSession carries its own default total
    timeout - so the probe is the whole of it.
    """

    def test_mounts_the_timeout_adapter_on_both_schemes(self):
        session = gsv._request_session()
        for prefix in ('http://', 'https://'):
            adapter = session.get_adapter(prefix + 'example.com')
            assert isinstance(adapter, gsv._TimeoutHTTPAdapter)

    def test_keeps_the_retry_policy_it_already_had(self):
        """The timeout is additive: #65 item 5 is about a missing timeout, not about retries."""
        adapter = gsv._request_session().get_adapter('https://example.com')
        assert adapter.max_retries.total == 5
        assert adapter.max_retries.connect == 5
        assert 429 in adapter.max_retries.status_forcelist

    def test_the_mounted_adapter_actually_injects_a_timeout(self, monkeypatch):
        """Behavioural, not just isinstance: a mounted adapter configured `timeout=None` would satisfy the
        type check and still hang. Session.send always passes timeout explicitly, as None when the caller
        set nothing, which is exactly what _get_response does."""
        captured = {}

        def fake_send(self, request, **kwargs):
            captured.update(kwargs)
            return 'response'

        monkeypatch.setattr(HTTPAdapter, 'send', fake_send)
        adapter = gsv._request_session().get_adapter('https://example.com')
        adapter.send('request', timeout=None)
        assert captured['timeout'] is not None
        assert captured['timeout'] > 0


# --- the probes' status rule, through the real _get_response and a real requests.Session (#166) -----------

class _CannedBody(BytesIO):
    """`Response.raw` for a canned answer. BytesIO already gives Image.open its read/seek and records
    `closed`; release_conn is the other half of what Response.close() calls on a real urllib3 body, so it is
    recorded too - the point of closing on the raising path is that the pooled connection goes back."""

    def __init__(self, data):
        super().__init__(data)
        self.released = False

    def release_conn(self):
        self.released = True


class _CannedCbkAdapter(BaseAdapter):
    """A transport adapter that answers every request from `answer(url) -> (status, body bytes)`.

    Mounted on a REAL requests.Session, so the whole of Session.send - hooks, cookie extraction, the
    redirect walk, the stream handling - runs exactly as it does against Google, and the only thing stubbed
    is the socket. Everything else in this file stubs _get_response itself, which is why none of it can see
    a status: this adapter is what does.
    """

    def __init__(self, answer):
        super().__init__()
        self.answer = answer
        self.served = []

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        # (status, body) or (status, body, headers): a Location header makes the real Session walk a
        # redirect, which is how a landing on Google's interstitial is modelled (#162).
        status, body, *extra = self.answer(request.url)
        response = requests.Response()
        response.status_code = status
        response.reason = 'canned'
        response.url = request.url
        response.request = request
        response.headers = CaseInsensitiveDict({'Content-Type': 'image/jpeg', **(extra[0] if extra else {})})
        response.raw = _CannedBody(body)
        self.served.append(response)
        return response

    def close(self):
        pass


def canned_cbk(monkeypatch, answer):
    """Route gsv's probe session through a _CannedCbkAdapter; returns the adapter, whose `served` lists
    every Response handed back, in order.

    Photometa is made unavailable too, as stub_probe does, so a download goes to the probe this adapter
    answers. Without it resolve_frame's photometa read went out through the depth session, which this adapter
    does not serve, to the real www.google.com (#222 step 2: found by conftest._no_network)."""
    adapter = _CannedCbkAdapter(answer)

    def photometa_unavailable(pano_id, session):
        raise gsv.DepthPayloadError('stubbed: the canned cbk adapter answers the probe path')

    monkeypatch.setattr(gsv, '_fetch_image_levels', photometa_unavailable)

    def session():
        s = requests.Session()
        s.mount('https://', adapter)
        s.mount('http://', adapter)
        return s

    monkeypatch.setattr(gsv_tiles, '_request_session', session)
    return adapter


def cbk_query(url, key):
    """One integer query parameter of a cbk URL - zoom, x or y."""
    return int(url.split('&%s=' % key)[1].split('&')[0])


# The committed bytes of a genuine out-of-range CBK answer, and a solid tile standing in for imagery.
BLACK_BODY = fixture_bytes('z3_blank_out_of_range.jpg')
IMAGERY_BODY = jpeg_bytes(RED, (16, 16))

# Statuses a 200-rule must refuse and the retry policy hands back as a body. The four 4xx are the ones
# #166 names; 206 and 304 are the reason the rule is `== 200` and not raise_for_status(), which passes both.
NON_200_STATUSES = [403, 404, 401, 410, 206, 304]


class TestAPermanentVerdictNeedsA200:
    """#166 option (b). resolve_zoom_and_dims' None is ledgered as a permanent downloaded=0, and it used to
    rest on two tiles decoding to exact black whatever status carried them. A 403 or 404 whose body happened
    to be a black JPEG was therefore a verdict that the pano is retired, written once and never re-asked.

    The rule is now "200 or raise" in _get_response, the one helper both probes ride. A raise is transient
    everywhere it lands: the image loop counts a failure and ledgers nothing, and refetch_panos counts a
    transient failure. Only the direction of error changes - a permanent verdict can become a retry, never
    the reverse.
    """

    PANO = 'statusPanoAAAAAAAAAAA'

    def pano_info(self):
        return {'pano_id': self.PANO, 'width': 1024, 'height': 512}

    def by_zoom(self, monkeypatch, answers):
        """Answer the zoom probe by zoom level: answers = {3: (status, body), 5: (status, body)}."""
        return canned_cbk(monkeypatch, lambda url: answers[cbk_query(url, 'zoom')])

    def test_two_200_black_tiles_are_still_the_permanent_verdict(self, monkeypatch):
        """The half of the rule that must NOT move: Google answers a retired id with a black 200, and that
        stays a None. Pinned through the real session, not assumed from the stubbed tests above."""
        adapter = self.by_zoom(monkeypatch, {3: (200, BLACK_BODY), 5: (200, BLACK_BODY)})

        assert gsv.resolve_zoom_and_dims(self.pano_info()) is None
        assert [cbk_query(r.url, 'zoom') for r in adapter.served] == [3, 5]

    def test_200_imagery_resolves_to_zoom_5(self, monkeypatch):
        self.by_zoom(monkeypatch, {3: (200, IMAGERY_BODY), 5: (200, IMAGERY_BODY)})

        assert gsv.resolve_zoom_and_dims(self.pano_info()) == (1024, 512, 5)

    @pytest.mark.parametrize('status', NON_200_STATUSES)
    def test_a_black_body_under_any_other_status_raises(self, monkeypatch, status):
        self.by_zoom(monkeypatch, {3: (status, BLACK_BODY), 5: (status, BLACK_BODY)})

        with pytest.raises(requests.HTTPError) as caught:
            gsv.resolve_zoom_and_dims(self.pano_info())

        assert caught.value.response.status_code == status
        assert 'panoid=%s' % self.PANO in str(caught.value), 'the error must name the URL it refused'

    @pytest.mark.parametrize('statuses', [(200, 403), (403, 200)], ids=['z3-200,z5-403', 'z3-403,z5-200'])
    def test_either_probes_status_counts(self, monkeypatch, statuses):
        """Both tiles found the verdict, so both need the 200. Black at both zooms, so the stake is exactly
        the permanent None."""
        z3, z5 = statuses
        self.by_zoom(monkeypatch, {3: (z3, BLACK_BODY), 5: (z5, BLACK_BODY)})

        with pytest.raises(requests.HTTPError):
            gsv.resolve_zoom_and_dims(self.pano_info())

    def test_the_refused_response_is_closed_so_its_connection_goes_back(self, monkeypatch):
        adapter = self.by_zoom(monkeypatch, {3: (403, BLACK_BODY), 5: (403, BLACK_BODY)})

        with pytest.raises(requests.HTTPError):
            gsv.resolve_zoom_and_dims(self.pano_info())

        refused = adapter.served[-1]
        assert refused.raw.closed
        assert refused.raw.released

    def test_download_single_pano_raises_instead_of_returning_the_permanent_failure(self, tmp_path,
                                                                                  monkeypatch):
        """DownloadResult.failure is what the image loop writes as downloaded=0 and never re-asks. A raise
        is one counted failure with no ledger row, so tomorrow's run asks again."""
        self.by_zoom(monkeypatch, {3: (403, BLACK_BODY), 5: (403, BLACK_BODY)})

        def no_fan_out(tiles):
            raise AssertionError('a refused probe must not reach the tile fan-out')

        monkeypatch.setattr(gsv_tiles, '_download_tiles', no_fan_out)

        with pytest.raises(requests.HTTPError):
            gsv.download_single_pano(str(tmp_path), self.pano_info())

        assert not os.path.exists(os.path.join(str(tmp_path), self.PANO[:2], self.PANO + '.jpg'))


class TestARefusedProbeIsPushback:
    """#162 after #166: the zoom probe is the first request every GSV pano makes, so a host-wide block is met
    there first - and since #166 a non-200 probe raises HTTPError instead of handing back a body. Through the
    real _get_response and a real requests.Session (only the socket is canned), what pushback_reason makes
    of each refusal shape. A pure-403 block used to be an ordinary failure here that the breaker never saw.
    """

    PANO = 'probePushbackAAAAAAAA'
    SORRY = 'https://www.google.com/sorry/index?continue=x'

    def pano_info(self):
        return {'pano_id': self.PANO, 'width': 1024, 'height': 512}

    def refused(self, monkeypatch, answer):
        adapter = canned_cbk(monkeypatch, answer)
        with pytest.raises(requests.RequestException) as caught:
            gsv.resolve_zoom_and_dims(self.pano_info())
        return adapter, caught.value

    def test_a_403_probe_is_pushback(self, monkeypatch):
        _, error = self.refused(monkeypatch, lambda url: (403, BLACK_BODY))

        assert isinstance(error, requests.HTTPError)
        assert gsv.pushback_reason(error) == 'HTTP 403'

    @pytest.mark.parametrize('status', [404, 410, 503])
    def test_another_status_is_not(self, monkeypatch, status):
        """503 here is the canned adapter handing it straight back; in production the retry policy owns it
        and gives up with a RetryError, which the amendment reads as weather too."""
        _, error = self.refused(monkeypatch, lambda url: (status, BLACK_BODY))

        assert gsv.pushback_reason(error) is None

    @pytest.mark.parametrize('landing_status', [503, 404, 200])
    def test_a_redirect_onto_the_interstitial_is_pushback_whatever_it_answers(self, monkeypatch, landing_status):
        """The 200 case never raised at all before: a captcha page is a 200, so the probe handed its HTML to
        PIL and the pano failed as an unreadable image. The landing URL is the refusal, as on the tile path."""
        def answer(url):
            if '/sorry/' in url:
                return landing_status, b'<html>unusual traffic</html>', {'Content-Type': 'text/html'}
            return 302, b'', {'Location': self.SORRY}

        adapter, error = self.refused(monkeypatch, answer)

        assert isinstance(error, requests.HTTPError)
        assert gsv.pushback_reason(error) == 'interstitial'
        assert [r.status_code for r in adapter.served] == [302, landing_status], 'one probe, never retried'
        assert adapter.served[-1].raw.closed, 'the landing is closed, like any refused probe'

    def test_control_a_redirect_that_lands_on_imagery_is_fine(self, monkeypatch):
        """So the test above measures the marker, not the redirect."""
        def answer(url):
            if 'moved' in url:
                return 200, IMAGERY_BODY
            return 302, b'', {'Location': url.replace('/cbk', '/moved')}

        canned_cbk(monkeypatch, answer)

        assert gsv.resolve_zoom_and_dims(self.pano_info()) == (1024, 512, 5)


class TestTheFrameProbeNeedsA200:
    """frame_covers_pano's documented failure direction is ACCEPTANCE: a probe that reads as exact black
    passes the frame, and refetch_panos then spends ~512 requests on a grid nothing confirmed. A non-200
    black body was that case exactly. It now raises, and never returns True."""

    PANO = 'statusPanoAAAAAAAAAAA'

    @pytest.mark.parametrize('status', NON_200_STATUSES)
    def test_a_black_body_under_any_other_status_raises(self, monkeypatch, status):
        canned_cbk(monkeypatch, lambda url: (status, BLACK_BODY))

        with pytest.raises(requests.HTTPError) as caught:
            gsv.frame_covers_pano(self.PANO, 13312, 6656, 5)

        assert caught.value.response.status_code == status
        assert 'panoid=%s' % self.PANO in str(caught.value), 'the error must name the URL it refused'

    @pytest.mark.parametrize('refused', [(26, 6), (0, 13), (25, 6)], ids=['x-probe', 'y-probe', 'in-grid'])
    def test_any_probes_status_counts(self, monkeypatch, refused):
        """The in-grid tile (#181) reads a black body as a REFUSAL, not an acceptance, so a non-200 there
        would only turn one transient into another - but it is still not evidence, and it still raises."""
        def answer(url):
            position = (cbk_query(url, 'x'), cbk_query(url, 'y'))
            if position == refused:
                return 403, BLACK_BODY
            return 200, IMAGERY_BODY if position == (25, 6) else BLACK_BODY

        canned_cbk(monkeypatch, answer)

        with pytest.raises(requests.HTTPError):
            gsv.frame_covers_pano(self.PANO, 13312, 6656, 5)

    def test_two_200_black_edges_and_a_200_in_grid_tile_cover_the_frame(self, monkeypatch):
        adapter = canned_cbk(monkeypatch, lambda url: (200, IMAGERY_BODY if (cbk_query(url, 'x'), cbk_query(url, 'y'))
                                                       == (25, 6) else BLACK_BODY))

        assert gsv.frame_covers_pano(self.PANO, 13312, 6656, 5) is True
        assert [(cbk_query(r.url, 'x'), cbk_query(r.url, 'y')) for r in adapter.served] == [(26, 6), (0, 13),
                                                                                               (25, 6)]

    def test_three_200_black_answers_are_a_refusal_not_a_cover(self, monkeypatch):
        """Black 200s everywhere is what CBK answers a retired pano (pinned in test_gsv_tile_contract.py).
        Before #181 that read as "covers"; now the in-grid tile refuses it. download_single_pano and
        refetch_pano never get here for a retired pano - the probe's None answers first (see
        TestTheProbeArmChecksTheFrame and TestRefetchRefusesAFrameLargerThanServed) - so this is only the
        check's own answer."""
        canned_cbk(monkeypatch, lambda url: (200, BLACK_BODY))

        with pytest.raises(gsv.FrameDisagreementError):
            gsv.frame_covers_pano(self.PANO, 13312, 6656, 5)

    def test_the_refused_response_is_closed(self, monkeypatch):
        adapter = canned_cbk(monkeypatch, lambda url: (404, BLACK_BODY))

        with pytest.raises(requests.HTTPError):
            gsv.frame_covers_pano(self.PANO, 13312, 6656, 5)

        assert adapter.served[-1].raw.closed
        assert adapter.served[-1].raw.released
