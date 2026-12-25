"""Tests for refetch_panos.py — the #73 repair pass.

The property this file exists to hold is narrow and load-bearing: **the stored panorama survives every
path but `replaced`**. About half of the labelled panoramas in the store no longer exist at Google, so
for a large share of any work-list the file on disk is the only copy there will ever be, and a repair
tool that can lose one is worse than no repair tool. So every refusal is asserted byte-for-byte against
the original, not merely by its return value. Since #122 the display copy beside it is held to the same
rule: the only path that may delete one is a failed rewrite after a swap has landed.

Network-free: the three gsv seams (#73's extraction) are stubbed, which is what they were extracted for.
The one place real bytes are used is the recovery measurement, which is pinned against the committed
`fover` fixture pair — a genuine 512 body and the 256 body CBK served for the same cell.
"""

import csv
import errno
import gzip
import io
import json
import logging
import os
import re
import sys

import numpy as np
import pytest
from PIL import Image

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO_ROOT, 'reports', 'scripts')
for _p in (REPO_ROOT, SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import downscale_panos  # noqa: E402
import refetch_panos as rp  # noqa: E402
from downloaders import common, gsv  # noqa: E402
from sidewalk_panorama_tools import gsv_tiles
from conftest import posix_only  # noqa: E402
from test_gsv_stitcher import BLACK_BODY, IMAGERY_BODY, canned_cbk, cbk_query  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'tiles')

PANO = 'refetchPanoAAAAAAAAAA'
# 13312x6656 is a real zoom-5 geometry, and the smallest one the band table covers - so the band arithmetic
# is exercised without any test decoding a 384 MB frame.
Z5_DIMS = (13312, 6656)


def store_with_pano(tmp_path, pano_id=PANO, dims=Z5_DIMS, mtime='2026-01-01', color=(90, 120, 60)):
    """A store holding one panorama, written old enough to be a `fover`-era file."""
    shard = tmp_path / pano_id[:2]
    shard.mkdir(parents=True, exist_ok=True)
    path = shard / (pano_id + '.jpg')
    # A tiny JPEG carrying a forged SOF is enough: every gate reads dimensions through the header reader,
    # never through a decode, which is the whole reason that reader exists.
    Image.new('RGB', (16, 8), color).save(str(path), 'JPEG')
    _forge_dimensions(str(path), dims)
    stamp = rp._parse_fixed_after(mtime)
    os.utime(str(path), (stamp, stamp))
    return str(path)


def _forge_dimensions(path, dims):
    """Rewrite the SOF header's width/height so a 16x8 JPEG reports `dims`.

    Cheaper than committing a 13312x6656 fixture, and exact for everything under test: no test here decodes
    a stored panorama except the measurement ones, which build their own images.
    """
    with open(path, 'rb') as f:
        data = bytearray(f.read())
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in gsv_sof_markers():
            data[i + 5:i + 7] = dims[1].to_bytes(2, 'big')
            data[i + 7:i + 9] = dims[0].to_bytes(2, 'big')
            break
        i += 1
    with open(path, 'wb') as f:
        f.write(bytes(data))


def gsv_sof_markers():
    from downloaders.common import SOF_MARKERS
    return SOF_MARKERS


def stub_seams(monkeypatch, resolve=None, fetch=None, covers=True):
    """Replace the three gsv seams; returns the list of (pano_id, width, height, zoom) fetches attempted."""
    fetched = []

    def default_resolve(pano_info):
        return int(pano_info['width']), int(pano_info['height']), 5

    def default_fetch(pano_id, width, height, zoom):
        return gsv.StitchedPano(Image.new('RGB', (width, height), (10, 200, 10)), 0, False)

    def recording_fetch(pano_id, width, height, zoom):
        fetched.append((pano_id, width, height, zoom))
        return (fetch or default_fetch)(pano_id, width, height, zoom)

    def frame_check(*args):
        if isinstance(covers, BaseException):
            raise covers
        return covers

    monkeypatch.setattr(gsv, 'resolve_zoom_and_dims', resolve or default_resolve)
    monkeypatch.setattr(gsv, 'frame_covers_pano', frame_check)
    monkeypatch.setattr(gsv, 'fetch_pano_image', recording_fetch)
    return fetched


# What the real frame_covers_pano raises for a frame larger than Google serves (#181).
SHRANK = gsv.FrameDisagreementError("frame disagreement: the app's frame is 16384x8192 but tile (31, 8), the "
                                    "last column of its 32x16 grid at zoom 5, is black, so Google serves this "
                                    "pano smaller")


def no_seams(monkeypatch):
    """Assert nothing reaches the network at all."""
    def boom(*args, **kwargs):
        raise AssertionError('this decision must cost zero requests')

    monkeypatch.setattr(gsv, 'resolve_zoom_and_dims', boom)
    monkeypatch.setattr(gsv, 'frame_covers_pano', boom)
    monkeypatch.setattr(gsv, 'fetch_pano_image', boom)


# --- work-list intake -----------------------------------------------------------------------------------

class TestReadWorklist:
    def write(self, path, rows, header='pano_id,width,height', gz=False):
        text = header + '\n' + '\n'.join(rows) + '\n'
        opener = gzip.open if gz else open
        with opener(str(path), 'wt', encoding='utf8', newline='') as f:
            f.write(text)
        return str(path)

    def test_it_reads_ids_and_dims(self, tmp_path):
        path = self.write(tmp_path / 'w.csv', ['abc,13312,6656'])

        assert rp.read_worklist(path) == [{'pano_id': 'abc', 'width': 13312, 'height': 6656}]

    def test_an_id_that_is_not_a_provider_id_is_skipped_aloud(self, tmp_path, capsys):
        """The id becomes a store path this pass may overwrite."""
        path = self.write(tmp_path / 'w.csv', ['../abc,13312,6656', 'abc,13312,6656'])

        assert rp.read_worklist(path) == [{'pano_id': 'abc', 'width': 13312, 'height': 6656}]
        assert 'not a provider id' in capsys.readouterr().out

    def test_it_reads_a_gzipped_worklist(self, tmp_path):
        path = self.write(tmp_path / 'w.csv.gz', ['abc,13312,6656'], gz=True)

        assert rp.read_worklist(path) == [{'pano_id': 'abc', 'width': 13312, 'height': 6656}]

    def test_numeric_ids_stay_strings(self, tmp_path):
        """The #46 bug class. A Mapillary-style all-numeric column infers int64 under pandas, and every
        pano_id[:2] shard slice then explodes - so this reads with `csv`, and this test is why."""
        path = self.write(tmp_path / 'w.csv', ['123456789012345,13312,6656'])

        (record,) = rp.read_worklist(path)
        assert record['pano_id'] == '123456789012345'
        assert isinstance(record['pano_id'], str)

    def test_it_dedupes_keeping_the_first(self, tmp_path):
        path = self.write(tmp_path / 'w.csv', ['abc,13312,6656', 'abc,16384,8192', 'def,13312,6656'])

        assert [r['pano_id'] for r in rp.read_worklist(path)] == ['abc', 'def']
        assert rp.read_worklist(path)[0]['width'] == 13312

    def test_blank_dims_are_omitted_rather_than_guessed(self, tmp_path):
        path = self.write(tmp_path / 'w.csv', ['abc,,'])

        assert rp.read_worklist(path) == [{'pano_id': 'abc'}]

    def test_dims_are_optional_columns(self, tmp_path):
        path = self.write(tmp_path / 'w.csv', ['abc'], header='pano_id')

        assert rp.read_worklist(path) == [{'pano_id': 'abc'}]

    def test_a_missing_id_column_fails_loudly_and_names_the_file(self, tmp_path):
        path = self.write(tmp_path / 'w.csv', ['1,2'], header='panoid,width')

        with pytest.raises(ValueError) as exc:
            rp.read_worklist(path)
        assert 'w.csv' in str(exc.value)

    def test_blank_rows_are_dropped(self, tmp_path):
        path = self.write(tmp_path / 'w.csv', [',13312,6656', 'abc,13312,6656'])

        assert [r['pano_id'] for r in rp.read_worklist(path)] == ['abc']

    def test_an_unparseable_dim_is_dropped_rather_than_failing_the_row(self, tmp_path):
        """The dims are an optimisation - `decide_without_fetching` reads the real frame off the stored
        file's header regardless. So a junk width costs this row its hint, not its repair; failing the
        whole work-list over one bad cell would strand every panorama after it."""
        path = self.write(tmp_path / 'w.csv', ['abc,wide,6656'])

        assert rp.read_worklist(path) == [{'pano_id': 'abc', 'height': 6656}]

    def test_an_infinite_dim_is_junk_too_not_a_crash(self, tmp_path):
        """int(float('inf')) is an OverflowError, not a ValueError - a different exception from the same
        junk cell, and one that would otherwise take the whole work-list down."""
        path = self.write(tmp_path / 'w.csv', ['abc,inf,6656'])

        assert rp.read_worklist(path) == [{'pano_id': 'abc', 'height': 6656}]


class TestWalkStore:
    def test_it_finds_every_stored_panorama_and_ignores_everything_else(self, tmp_path):
        store_with_pano(tmp_path, 'aaBBccDDeeFFggHHiiJJ')
        store_with_pano(tmp_path, 'zzYYxxWWvvUUttSSrrQQ')
        (tmp_path / 'aa' / 'aaBBccDDeeFFggHHiiJJ.depth.npz').write_bytes(b'not an image')
        (tmp_path / 'log.csv').write_text('a,b\n')

        assert sorted(r['pano_id'] for r in rp.walk_store(str(tmp_path))) == \
            ['aaBBccDDeeFFggHHiiJJ', 'zzYYxxWWvvUUttSSrrQQ']

    def test_a_jpg_outside_the_shard_layout_is_not_a_panorama(self, tmp_path):
        """A crops tree under the store root holds one <label_id>.jpg per label; a stray file at the top
        level or a file in the wrong shard is not a pano either. Each would come back `absent` - the
        reconstructed <id[:2]>/<id>.jpg path does not exist - which is a summary line of noise per file."""
        store_with_pano(tmp_path, 'aaBBccDDeeFFggHHiiJJ')
        crops = tmp_path / 'crops' / '1'
        crops.mkdir(parents=True)
        (crops / '12345.jpg').write_bytes(b'\xff\xd8')
        (tmp_path / 'stray.jpg').write_bytes(b'\xff\xd8')
        (tmp_path / 'aa' / 'zzWrongShardXXXXXXXX.jpg').write_bytes(b'\xff\xd8')

        assert [r['pano_id'] for r in rp.walk_store(str(tmp_path))] == ['aaBBccDDeeFFggHHiiJJ']


class TestLoadLedger:
    def test_it_reads_ledgered_outcomes_and_skips_the_header(self, tmp_path):
        path = tmp_path / rp.LEDGER_FILENAME
        path.write_text('pano_id,status\nabc,replaced\ndef,gone\n')

        assert rp.load_ledger(str(path)) == {'abc', 'def'}

    def test_zero_request_and_undersized_rows_are_re_examined_not_honoured(self, tmp_path):
        """An earlier version of this script ledgered every outcome. Those rows must not settle anything:
        `already_clean` and `dims_changed` were decided under that run's flags, the other three cost nothing
        to re-decide, and `undersized` is a verdict on the request rather than the panorama."""
        path = tmp_path / rp.LEDGER_FILENAME
        path.write_text('pano_id,status\n' + ''.join(
            '%s,%s\n' % (status, status) for status in
            ('absent', 'unreadable', 'not_affected', 'already_clean', 'dims_changed', 'undersized')))

        assert rp.load_ledger(str(path)) == set()

    def test_a_torn_line_costs_one_re_examined_panorama_not_a_crash(self, tmp_path):
        """The #55 lesson: a ledger damaged by a crash mid-append must degrade, not take every future run
        down with it."""
        path = tmp_path / rp.LEDGER_FILENAME
        path.write_text('pano_id,status\nabc,replaced\ndef\n,\nghi,gone\n')

        assert rp.load_ledger(str(path)) == {'abc', 'ghi'}

    def test_an_unknown_status_is_ignored(self, tmp_path):
        """A ledger from a newer version of this script degrades to re-examining those panoramas, which is
        safe: every gate re-runs, and the zero-request ones cost nothing."""
        path = tmp_path / rp.LEDGER_FILENAME
        path.write_text('pano_id,status\nabc,teleported\n')

        assert rp.load_ledger(str(path)) == set()

    def test_a_missing_ledger_is_an_empty_one(self, tmp_path):
        assert rp.load_ledger(str(tmp_path / 'nope.csv')) == set()


# --- the zero-request decisions -------------------------------------------------------------------------

class TestDecideWithoutFetching:
    def decide(self, tmp_path, record=None, mtime_cutoff='2026-08-07', allow_dims_change=False):
        return rp.decide_without_fetching(str(tmp_path), record or {'pano_id': PANO},
                                          rp._parse_fixed_after(mtime_cutoff), allow_dims_change)

    def test_no_stored_image_is_absent_because_this_repairs_and_never_backfills(self, tmp_path):
        assert self.decide(tmp_path) == ('absent', None)

    def test_an_unreadable_stored_file_is_left_for_a_human(self, tmp_path):
        shard = tmp_path / PANO[:2]
        shard.mkdir()
        (shard / (PANO + '.jpg')).write_bytes(b'not a jpeg at all')

        assert self.decide(tmp_path) == ('unreadable', None)

    def test_a_pre_zoom5_frame_is_not_affected(self, tmp_path):
        """3328x1664 is a max-zoom-3 panorama. CBK served those at full size at every level, so there is
        nothing to recover - and skipping them without a request is what keeps a store sweep affordable."""
        store_with_pano(tmp_path, dims=(3328, 1664))

        assert self.decide(tmp_path) == ('not_affected', None)

    def test_a_file_written_after_the_fix_is_already_clean(self, tmp_path):
        store_with_pano(tmp_path, mtime='2026-08-08')

        assert self.decide(tmp_path) == ('already_clean', None)

    def test_a_file_written_on_the_cutoff_day_counts_as_clean(self, tmp_path):
        store_with_pano(tmp_path, mtime='2026-08-07')

        assert self.decide(tmp_path) == ('already_clean', None)

    def test_an_older_zoom5_frame_is_fetched_at_the_stored_dims(self, tmp_path):
        store_with_pano(tmp_path)

        assert self.decide(tmp_path) == (None, Z5_DIMS)

    def test_a_worklist_frame_that_disagrees_stops_the_panorama(self, tmp_path):
        """Recovering polar resolution and re-framing a panorama are different decisions. The second moves
        every label's pixel coordinates relative to the image, so it is opt-in and costs zero requests to
        refuse."""
        store_with_pano(tmp_path)
        record = {'pano_id': PANO, 'width': 16384, 'height': 8192}

        assert self.decide(tmp_path, record) == ('dims_changed', None)

    def test_allow_dims_change_fetches_at_the_worklist_frame_instead(self, tmp_path):
        # Not the 13312x6656 -> 16384x8192 pair: since #274 that one stays dims_changed under this flag and
        # goes through --recover-truncated's match gate instead (TestRecoverTruncatedDecisions).
        store_with_pano(tmp_path, dims=(16384, 8192))
        record = {'pano_id': PANO, 'width': Z5_DIMS[0], 'height': Z5_DIMS[1]}

        assert self.decide(tmp_path, record, allow_dims_change=True) == (None, Z5_DIMS)

    def test_a_worklist_frame_that_agrees_is_not_a_change(self, tmp_path):
        store_with_pano(tmp_path)
        record = {'pano_id': PANO, 'width': Z5_DIMS[0], 'height': Z5_DIMS[1]}

        assert self.decide(tmp_path, record) == (None, Z5_DIMS)

    def test_the_zero_request_decisions_really_cost_nothing(self, tmp_path, monkeypatch):
        no_seams(monkeypatch)
        store_with_pano(tmp_path, dims=(3328, 1664))

        assert rp.refetch_store(str(tmp_path), [{'pano_id': PANO}])['not_affected'] == 1

    @staticmethod
    def keep_original_beside(path):
        """A #185 Part 2 `<pano_id>.native` beside the stored pano (its bytes do not matter here)."""
        native = common.native_original_path(path)
        with open(native, 'wb') as f:
            f.write(b'a kept original')
        return native

    def test_a_pano_with_a_kept_original_is_never_fetched(self, tmp_path):
        """#185 Part 2: the stored `.jpg` is a resampled copy of the `.native` beside it. A swap of the copy alone
        would leave the pair disagreeing, so a pano with an original is refused at zero requests - at both exits
        that would otherwise fetch, including --allow-dims-change with a work-list frame."""
        self.keep_original_beside(store_with_pano(tmp_path))

        assert self.decide(tmp_path) == ('kept_original', None)
        record = {'pano_id': PANO, 'width': 16384, 'height': 8192}
        assert self.decide(tmp_path, record, allow_dims_change=True) == ('kept_original', None)

    @pytest.mark.parametrize('case', ['absent', 'unreadable', 'not_affected', 'already_clean', 'dims_changed'])
    def test_the_cheaper_answers_still_come_first(self, tmp_path, case):
        """The check is one stat, spent only on a pano that would otherwise spend requests, so every earlier
        zero-request answer is unchanged by an original beside the pano."""
        shard = tmp_path / PANO[:2]
        shard.mkdir()
        path = str(shard / (PANO + '.jpg'))
        record = None
        if case == 'unreadable':
            (shard / (PANO + '.jpg')).write_bytes(b'not a jpeg at all')
        elif case == 'not_affected':
            store_with_pano(tmp_path, dims=(3328, 1664))
        elif case == 'already_clean':
            store_with_pano(tmp_path, mtime='2026-08-08')
        elif case == 'dims_changed':
            store_with_pano(tmp_path)
            record = {'pano_id': PANO, 'width': 16384, 'height': 8192}
        self.keep_original_beside(path)

        assert self.decide(tmp_path, record) == (case, None)

    def test_kept_original_is_an_outcome_that_is_never_ledgered(self, tmp_path):
        assert 'kept_original' in rp.OUTCOMES
        assert 'kept_original' not in rp.LEDGERED_OUTCOMES
        assert 'kept_original' not in rp.FAN_OUT_OUTCOMES
        path = tmp_path / rp.LEDGER_FILENAME
        path.write_text('pano_id,status\nabc,kept_original\n')
        assert rp.load_ledger(str(path)) == set()


# --- the acceptance gates -------------------------------------------------------------------------------

class TestRefetchPanoRefusals:
    """Every refusal must leave the stored bytes exactly as they were. Asserted on the bytes, not the
    return value: a gate that returns the right word while having already overwritten the file is the
    failure this tool cannot have.

    The display copy beside the panorama is held to the same standard (#122). _refresh_display_copy can now
    DELETE it, on the one path where a rewrite failed after a landed swap, and a delete that leaked onto a
    refusal path would take a copy of imagery the tool had just decided to keep. So run() seeds one at the
    production cap and every refusal asserts it survived, byte for byte, beside the panorama.
    """

    def seed_sidecar(self, pano_path):
        """A display copy at the production cap, beside the panorama. Its content is arbitrary: the tests
        only compare it with itself."""
        self.sidecar = common.downscaled_sidecar_path(pano_path)
        Image.new('RGB', (16, 8), (200, 20, 20)).save(self.sidecar, 'JPEG')
        self.sidecar_before = open(self.sidecar, 'rb').read()

    def assert_sidecar_survived(self):
        assert os.path.exists(self.sidecar), 'a refusal deleted the display copy'
        assert open(self.sidecar, 'rb').read() == self.sidecar_before

    def run(self, tmp_path, monkeypatch, resolve=None, fetch=None, max_black=rp.MAX_BLACK_FRACTION,
            covers=True, with_sidecar=True):
        path = store_with_pano(tmp_path)
        if with_sidecar:
            self.seed_sidecar(path)
        before = open(path, 'rb').read()
        stub_seams(monkeypatch, resolve=resolve, fetch=fetch, covers=covers)
        outcome = rp.refetch_pano(str(tmp_path), {'pano_id': PANO}, Z5_DIMS, max_black, False, [])
        return outcome, before, open(path, 'rb').read(), tmp_path / PANO[:2]

    def test_a_retired_panorama_is_gone_and_the_stored_copy_is_kept(self, tmp_path, monkeypatch):
        """The case that makes non-destructiveness non-negotiable: ~52% of labelled panoramas are here."""
        outcome, before, after, _shard = self.run(tmp_path, monkeypatch, resolve=lambda info: None)

        assert outcome == 'gone'
        assert after == before
        self.assert_sidecar_survived()

    def test_a_pano_google_now_serves_larger_is_refused_before_the_fan_out(self, tmp_path, monkeypatch):
        """The only silent-corruption path in the tool, and the one gate that can see it.

        Requesting a 26x13 grid for a pano Google now holds at 32x16 returns the top-left 81% of it - at
        the stored file's exact dimensions, with zero undersized tiles and no black anywhere. Every other
        gate passes it. The frame probe is spent BEFORE the fan-out, so a bad frame costs two requests
        rather than 514.
        """
        fetched = []
        outcome, before, after, _shard = self.run(
            tmp_path, monkeypatch, covers=False,
            fetch=lambda p, w, h, z: fetched.append(1) or gsv.StitchedPano(
                Image.new('RGB', (w, h), (1, 2, 3)), 0, False))

        assert outcome == 'frame_grew'
        assert after == before
        self.assert_sidecar_survived()
        assert fetched == [], 'the frame probe must run before the 512-tile fan-out'

    def test_a_pano_google_now_serves_smaller_is_frame_shrank_before_the_fan_out(self, tmp_path, monkeypatch):
        """#181: the opposite mismatch - the stored frame is larger than Google serves - is an ANSWER about
        the pano, returned as `frame_shrank`, never raised: a raise feeds the consecutive-failure breaker,
        and a work-list of these (#213's black-band list) stopped every pass after five."""
        fetched = []
        outcome, before, after, _shard = self.run(
            tmp_path, monkeypatch, covers=SHRANK,
            fetch=lambda p, w, h, z: fetched.append(1) or gsv.StitchedPano(
                Image.new('RGB', (w, h), (1, 2, 3)), 0, False))

        assert outcome == 'frame_shrank'
        assert after == before
        self.assert_sidecar_survived()
        assert fetched == [], 'the frame check must run before the 512-tile fan-out'

    def test_frame_shrank_is_counted_but_not_ledgered(self):
        """Retried on the next pass (the app's frame or Google can change), but not a failure."""
        assert 'frame_shrank' in rp.OUTCOMES
        assert 'frame_shrank' not in rp.LEDGERED_OUTCOMES
        assert 'frame_shrank' not in rp.FAN_OUT_OUTCOMES

    def test_a_fallback_zoom_is_refused_because_swapping_would_be_a_downgrade(self, tmp_path, monkeypatch):
        outcome, before, after, _shard = self.run(
            tmp_path, monkeypatch,
            fetch=lambda p, w, h, z: gsv.StitchedPano(Image.new('RGB', (w, h), (1, 2, 3)), 0, True))

        assert outcome == 'upscaled'
        assert after == before
        self.assert_sidecar_survived()

    def test_an_undersized_tile_means_there_is_nothing_to_gain(self, tmp_path, monkeypatch):
        outcome, before, after, _shard = self.run(
            tmp_path, monkeypatch,
            fetch=lambda p, w, h, z: gsv.StitchedPano(Image.new('RGB', (w, h), (1, 2, 3)), 7, False))

        assert outcome == 'undersized'
        assert after == before
        self.assert_sidecar_survived()

    def test_a_black_bordered_stitch_is_refused(self, tmp_path, monkeypatch):
        """A reported frame larger than what Google serves fills the out-of-range tiles with black. At
        13312/16384 that is 34% of the frame, which sails under the stitcher's own 50% limit."""
        def mostly_black(p, w, h, z):
            image = Image.new('RGB', (w, h), (0, 0, 0))
            image.paste(Image.new('RGB', (w, h // 2), (30, 60, 90)), (0, 0))
            return gsv.StitchedPano(image, 0, False)

        outcome, before, after, _shard = self.run(tmp_path, monkeypatch, fetch=mostly_black)

        assert outcome == 'too_black'
        assert after == before
        self.assert_sidecar_survived()

    def test_a_clean_stitch_is_swapped_in(self, tmp_path, monkeypatch):
        # No copy seeded: rewriting one from a 13312-wide frame is a real resize, and
        # TestTheDisplayCopyFollowsTheSwap owns that path at a cheap cap.
        outcome, before, after, shard = self.run(tmp_path, monkeypatch, with_sidecar=False)

        assert outcome == 'replaced'
        assert after != before
        with Image.open(shard / (PANO + '.jpg')) as im:
            assert im.size == Z5_DIMS
        assert list(shard.glob('*.part')) == []

    def test_a_write_that_dies_half_way_leaves_the_original_and_no_part_file(self, tmp_path, monkeypatch):
        """The failure atomic_output_path exists for: a store that fills, or an sshfs mount that drops,
        part-way through a 10 MB save.

        The fake write puts bytes on disk BEFORE raising, which is what makes this discriminating. A save
        that merely raises cannot tell an atomic write from a direct one - both leave the original alone -
        so a version of this test that only raised passed against a `stitched.image.save(final_path)`
        mutant, i.e. against a tool that truncates a panorama Google may no longer have.
        """
        path = store_with_pano(tmp_path)
        self.seed_sidecar(path)
        before = open(path, 'rb').read()

        def half_written_save(target, *args, **kwargs):
            with open(target, 'wb') as f:
                f.write(b'\xff\xd8truncated garbage')
            raise OSError('store went away mid-write')

        def fetch(p, w, h, z):
            # A real frame, so every gate ahead of the save runs for real; only the write explodes.
            image = Image.new('RGB', (w, h), (10, 200, 10))
            image.save = half_written_save
            return gsv.StitchedPano(image, 0, False)

        stub_seams(monkeypatch, fetch=fetch)

        with pytest.raises(OSError):
            rp.refetch_pano(str(tmp_path), {'pano_id': PANO}, Z5_DIMS, rp.MAX_BLACK_FRACTION, False, [])

        assert open(path, 'rb').read() == before
        assert list((tmp_path / PANO[:2]).glob('*.part')) == []
        # A save that raises never reaches the copy: neither its rewrite nor, on the rewrite's failure,
        # its delete may run ahead of the panorama landing.
        self.assert_sidecar_survived()

    def test_the_gates_run_before_any_write_even_when_several_would_fire(self, tmp_path, monkeypatch):
        """Ordering: upscaled is reported ahead of undersized because it is the more damaging swap, but the
        point of the test is that neither writes."""
        outcome, before, after, _shard = self.run(
            tmp_path, monkeypatch,
            fetch=lambda p, w, h, z: gsv.StitchedPano(Image.new('RGB', (w, h), (1, 2, 3)), 9, True))

        assert outcome == 'upscaled'
        assert after == before
        self.assert_sidecar_survived()


class TestRefetchKeepsItsPre74Decisions:
    """#74 moved the nightly zoom onto photometa's reported levels. refetch_panos must not follow it there by
    accident (#74 review item 2): through photometa, both cases below turn from a refusal into a swap, on the
    tool whose refusals are the feature. So resolve_zoom_and_dims stays on the probe, and this runs through
    the REAL gsv seams - only photometa, CBK and the tile fan-out are faked - which is what the stubbed-seam
    tests above cannot see. Whether refetch should adopt photometa's decisions is a separate decision."""

    S16 = [(512 * 2 ** k, 256 * 2 ** k) for k in range(6)]
    S5 = [(336 * 2 ** k, 168 * 2 ** k) for k in range(5)]     # a five-level pano, 5376x2688 at the top

    def run(self, tmp_path, monkeypatch, stored, sizes):
        path = store_with_pano(tmp_path, dims=stored)
        before = open(path, 'rb').read()
        grey, black = _jpeg((90, 90, 90), 512), _jpeg((0, 0, 0), 16)
        asked = []

        def photometa(pano_id, session):
            # Answers correctly, so a refetch that asked it would get a consistent native zoom and swap.
            asked.append(pano_id)
            return gsv.ImageLevels(list(sizes), (512, 512))

        def cbk(url, session, stream=False):
            query = dict(part.split('=', 1) for part in url.split('?', 1)[1].split('&'))
            zoom, x, y = int(query['zoom']), int(query['x']), int(query['y'])
            inside = zoom < len(sizes) and x * 512 < sizes[zoom][0] and y * 512 < sizes[zoom][1]
            return io.BytesIO(grey if inside else black)

        async def tiles(requested):
            return [(x, y, grey) for x, y, _url in requested]

        monkeypatch.setattr(gsv, '_fetch_image_levels', photometa)
        monkeypatch.setattr(gsv_tiles, '_get_response', cbk)
        monkeypatch.setattr(gsv_tiles, '_download_tiles', tiles)
        outcome = rp.refetch_pano(str(tmp_path), {'pano_id': PANO}, stored, rp.MAX_BLACK_FRACTION, False, [])
        return outcome, before, open(path, 'rb').read(), asked

    def test_a_stored_frame_smaller_than_google_serves_is_still_frame_grew(self, tmp_path, monkeypatch):
        """8192x4096 stored, 16384 served: photometa would pick a native zoom 4 and swap."""
        outcome, before, after, asked = self.run(tmp_path, monkeypatch, (8192, 4096), self.S16)

        assert outcome == 'frame_grew'
        assert after == before
        assert asked == []

    def test_a_five_level_pano_is_still_upscaled(self, tmp_path, monkeypatch):
        """5376x2688, max zoom 4: the probe finds zoom 5 black and zoom 3 live, so the stitch is an upscale."""
        outcome, before, after, asked = self.run(tmp_path, monkeypatch, (5376, 2688), self.S5)

        assert outcome == 'upscaled'
        assert after == before
        assert asked == []

    def test_refetch_never_reads_or_writes_the_block_latch(self, tmp_path, monkeypatch):
        """A refusal met by refetch would otherwise write the shared latch and stand the nightly depth phase
        down; and a fresh latch must not change what refetch asks."""
        monkeypatch.setattr(gsv, '_block_latch_age_hours', lambda path: pytest.fail('refetch read the latch'))
        monkeypatch.setattr(gsv, '_write_block_latch', lambda path: pytest.fail('refetch wrote the latch'))

        outcome, _before, _after, asked = self.run(tmp_path, monkeypatch, (8192, 4096), self.S16)

        assert outcome == 'frame_grew' and asked == []


def _jpeg(color, size):
    buf = io.BytesIO()
    Image.new('RGB', (size, size), color).save(buf, 'jpeg')
    return buf.getvalue()


# --- the run loop ---------------------------------------------------------------------------------------

class TestRefetchStore:
    def test_a_kept_original_and_its_copy_survive_a_pass_byte_for_byte(self, tmp_path, monkeypatch):
        """#185 Part 2: the battery's rule, for the new zero-request outcome."""
        path = store_with_pano(tmp_path)
        native = TestDecideWithoutFetching.keep_original_beside(path)
        before = (open(path, 'rb').read(), open(native, 'rb').read())
        no_seams(monkeypatch)

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': PANO}])

        assert counts['kept_original'] == 1
        assert (open(path, 'rb').read(), open(native, 'rb').read()) == before
        assert rp.load_ledger(str(tmp_path / rp.LEDGER_FILENAME)) == set()

    def test_request_spending_outcomes_are_ledgered_and_transient_ones_are_not(self, tmp_path, monkeypatch):
        store_with_pano(tmp_path, 'aaAAAAAAAAAAAAAAAAAA')
        store_with_pano(tmp_path, 'bbBBBBBBBBBBBBBBBBBB')

        def fetch(pano_id, w, h, z):
            if pano_id.startswith('bb'):
                raise OSError('network blip')
            return gsv.StitchedPano(Image.new('RGB', (w, h), (5, 5, 5)), 0, False)

        stub_seams(monkeypatch, fetch=fetch)
        counts = rp.refetch_store(str(tmp_path), [{'pano_id': 'aaAAAAAAAAAAAAAAAAAA'},
                                                  {'pano_id': 'bbBBBBBBBBBBBBBBBBBB'}])

        assert counts['replaced'] == 1
        assert counts['transient_failures'] == 1
        assert rp.load_ledger(str(tmp_path / rp.LEDGER_FILENAME)) == {'aaAAAAAAAAAAAAAAAAAA'}

    def test_a_second_run_over_a_finished_store_costs_nothing(self, tmp_path, monkeypatch):
        store_with_pano(tmp_path)
        records = [{'pano_id': PANO}]
        stub_seams(monkeypatch)
        rp.refetch_store(str(tmp_path), records)

        no_seams(monkeypatch)
        counts = rp.refetch_store(str(tmp_path), records)

        assert counts['skipped_ledgered'] == 1

    def test_a_lost_ledger_still_costs_nothing_after_a_finished_sweep(self, tmp_path, monkeypatch):
        """The mtime gate is the belt to the ledger's braces: a re-fetched file is newer than the fix date,
        so a store whose ledger was deleted re-examines every panorama and fetches none of them."""
        store_with_pano(tmp_path)
        stub_seams(monkeypatch)
        rp.refetch_store(str(tmp_path), [{'pano_id': PANO}])
        os.remove(str(tmp_path / rp.LEDGER_FILENAME))

        no_seams(monkeypatch)
        counts = rp.refetch_store(str(tmp_path), [{'pano_id': PANO}])

        assert counts['already_clean'] == 1

    def test_zero_request_outcomes_are_not_ledgered_so_a_flag_can_be_corrected_later(self, tmp_path,
                                                                                    monkeypatch):
        """The scenario docs/ops.md walks the operator into: run with the default --fixed-after, learn the
        box only picked the fix up two weeks later, re-run with the right date. A ledgered `already_clean`
        would have locked the first run's wrong date in for every file in that window."""
        store_with_pano(tmp_path, mtime='2026-08-10')
        no_seams(monkeypatch)
        first = rp.refetch_store(str(tmp_path), [{'pano_id': PANO}],
                                 fixed_after=rp._parse_fixed_after('2026-08-07'))
        assert first['already_clean'] == 1
        assert rp.load_ledger(str(tmp_path / rp.LEDGER_FILENAME)) == set()

        fetched = stub_seams(monkeypatch)
        second = rp.refetch_store(str(tmp_path), [{'pano_id': PANO}],
                                  fixed_after=rp._parse_fixed_after('2026-08-20'))

        assert second['replaced'] == 1
        assert len(fetched) == 1

    def test_dims_changed_is_re_decided_when_allow_dims_change_is_turned_on_later(self, tmp_path,
                                                                                  monkeypatch):
        """Same rule, the other flag: 72 of Seattle's 7,914 stop at dims_changed under the default, and a
        later pass that opts into re-framing must reach them."""
        # A non-pair frame change: the 13312x6656 -> 16384x8192 pair is --recover-truncated's since #274.
        store_with_pano(tmp_path, dims=(16384, 8192))
        record = {'pano_id': PANO, 'width': Z5_DIMS[0], 'height': Z5_DIMS[1]}
        no_seams(monkeypatch)
        assert rp.refetch_store(str(tmp_path), [record])['dims_changed'] == 1

        fetched = stub_seams(monkeypatch)
        counts = rp.refetch_store(str(tmp_path), [record], allow_dims_change=True)

        assert counts['replaced'] == 1
        assert fetched == [(PANO, Z5_DIMS[0], Z5_DIMS[1], 5)]

    def test_undersized_is_not_ledgered_and_three_in_a_row_stop_the_run(self, tmp_path, monkeypatch):
        """#73's tripwire, made to trip. If `fover` or an equivalent ever comes back, every fan-out returns
        undersized bodies; a per-pano permanent row would burn the whole work-list against a bug in the URL
        and exit 0 while doing it. So: unledgered, and the run stops after MAX_CONSECUTIVE_UNDERSIZED."""
        n = rp.MAX_CONSECUTIVE_UNDERSIZED + 3
        ids = ['p%02d%s' % (i, 'X' * 17) for i in range(n)]
        for pano_id in ids:
            store_with_pano(tmp_path, pano_id)
        fetched = stub_seams(
            monkeypatch, fetch=lambda p, w, h, z: gsv.StitchedPano(Image.new('RGB', (w, h), (1, 2, 3)),
                                                                   320, False))

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': p} for p in ids])

        assert counts['stop_reason'] == 'undersized'
        assert counts['undersized'] == rp.MAX_CONSECUTIVE_UNDERSIZED
        assert len(fetched) == rp.MAX_CONSECUTIVE_UNDERSIZED
        assert rp.load_ledger(str(tmp_path / rp.LEDGER_FILENAME)) == set()
        assert 'undersized' not in (tmp_path / rp.LEDGER_FILENAME).read_text()

    def test_a_clean_fan_out_resets_the_undersized_count_but_gone_does_not(self, tmp_path, monkeypatch):
        """Half of any work-list is `gone`, and those never fetched a tile - so they must not break up a
        run of undersized fan-outs, or the breaker could never trip on a real work-list. A fan-out that
        came back clean is evidence the other way, and does reset it."""
        ids = ['p%02d%s' % (i, 'X' * 17) for i in range(7)]
        for pano_id in ids:
            store_with_pano(tmp_path, pano_id)
        # Order is shuffled, so script the verdicts by call number rather than by id.
        script = iter(['undersized', 'gone', 'undersized', 'replaced', 'undersized', 'gone', 'undersized'])
        state = {}

        def resolve(pano_info):
            state['verdict'] = next(script)
            return None if state['verdict'] == 'gone' else (int(pano_info['width']),
                                                             int(pano_info['height']), 5)

        def fetch(p, w, h, z):
            return gsv.StitchedPano(Image.new('RGB', (w, h), (1, 2, 3)),
                                    320 if state['verdict'] == 'undersized' else 0, False)

        stub_seams(monkeypatch, resolve=resolve, fetch=fetch)
        counts = rp.refetch_store(str(tmp_path), [{'pano_id': p} for p in ids])

        # undersized, (gone), undersized = 2 in a row; replaced resets; undersized, (gone), undersized = 2.
        assert 'stop_reason' not in counts
        assert counts['undersized'] == 4 and counts['gone'] == 2 and counts['replaced'] == 1

    def test_candidates_are_shuffled_so_a_failing_head_block_cannot_stall_every_run(self, tmp_path,
                                                                                     monkeypatch):
        """A transient failure leaves no ledger row, and the breaker stops the run after five in a row. On a
        stable order, five persistently failing panoramas at the head would therefore stop every run before
        it reached new work. The shuffle is what breaks that up, and it deliberately discards the order a
        work-list was written in - so this pins that it happens."""
        shuffled = []
        monkeypatch.setattr(rp.random, 'shuffle', lambda seq: shuffled.append(list(seq)))
        ids = ['p%02d%s' % (i, 'X' * 17) for i in range(3)]
        for pano_id in ids:
            store_with_pano(tmp_path, pano_id)
        stub_seams(monkeypatch)

        rp.refetch_store(str(tmp_path), [{'pano_id': p} for p in ids])

        assert shuffled == [[{'pano_id': p} for p in ids]]

    def test_dry_run_makes_no_requests_and_writes_no_ledger(self, tmp_path, monkeypatch):
        store_with_pano(tmp_path)
        no_seams(monkeypatch)

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': PANO}], dry_run=True)

        assert counts['would_fetch'] == 1
        assert not (tmp_path / rp.LEDGER_FILENAME).exists()

    def test_it_never_touches_the_nightly_ledgers_or_the_depth_artifacts(self, tmp_path, monkeypatch):
        """Explicit non-goal, asserted rather than documented. The image ledger in particular still reads
        `downloaded=1` for a repaired panorama, which is correct - it IS downloaded."""
        store_with_pano(tmp_path)
        sentinels = {}
        # Three fields, because that is what a current ledger holds (#114). A two-field sentinel would
        # still pass - this asserts the bytes are untouched - but it would stop representing the file the
        # repair pass actually runs beside, which is the whole point of a sentinel.
        for name, body in (('pano_id_log.csv',
                            'pano_id,downloaded,fetched_at\n%s,1,2026-09-10 11:04:05.123456-07:00\n' % PANO),
                           ('depth_log.csv', 'pano_id,status\n%s,saved\n' % PANO),
                           ('log.csv', '2026-01-01,0,0,0,0,0\n')):
            (tmp_path / name).write_text(body)
            sentinels[name] = body
        artifact = tmp_path / PANO[:2] / (PANO + '.depth.npz')
        artifact.write_bytes(b'depth artifact bytes')

        stub_seams(monkeypatch)
        rp.refetch_store(str(tmp_path), [{'pano_id': PANO}])

        for name, body in sentinels.items():
            assert (tmp_path / name).read_text() == body
        assert artifact.read_bytes() == b'depth artifact bytes'

    def test_max_panos_stops_the_run(self, tmp_path, monkeypatch):
        for i in range(4):
            store_with_pano(tmp_path, 'p%d%s' % (i, 'X' * 18))
        fetched = stub_seams(monkeypatch)

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': 'p%d%s' % (i, 'X' * 18)} for i in range(4)],
                                  max_panos=2)

        assert len(fetched) == 2
        assert counts['stop_reason'] == 'max-panos'

    def test_max_runtime_stops_the_run(self, tmp_path, monkeypatch):
        for i in range(3):
            store_with_pano(tmp_path, 'p%d%s' % (i, 'X' * 18))
        stub_seams(monkeypatch)

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': 'p%d%s' % (i, 'X' * 18)} for i in range(3)],
                                  max_runtime_minutes=0.0)

        assert counts['stop_reason'] == 'max-runtime'
        assert not counts.get('replaced')

    def test_the_breaker_trips_rather_than_spending_the_budget_on_a_wall(self, tmp_path, monkeypatch):
        n = rp.MAX_CONSECUTIVE_FAILURES + 3
        for i in range(n):
            store_with_pano(tmp_path, 'p%02d%s' % (i, 'X' * 17))

        def always_fails(*args, **kwargs):
            raise OSError('google is refusing us')

        fetched = stub_seams(monkeypatch, fetch=always_fails)
        counts = rp.refetch_store(str(tmp_path),
                                  [{'pano_id': 'p%02d%s' % (i, 'X' * 17)} for i in range(n)])

        assert counts['stop_reason'] == 'consecutive-failures'
        assert len(fetched) == rp.MAX_CONSECUTIVE_FAILURES
        assert rp.load_ledger(str(tmp_path / rp.LEDGER_FILENAME)) == set()

    def test_a_success_resets_the_breaker(self, tmp_path, monkeypatch):
        n = rp.MAX_CONSECUTIVE_FAILURES + 2
        ids = ['p%02d%s' % (i, 'X' * 17) for i in range(n)]
        for pano_id in ids:
            store_with_pano(tmp_path, pano_id)
        state = {'calls': 0}

        def alternating(pano_id, w, h, z):
            state['calls'] += 1
            if state['calls'] % 2:
                raise OSError('blip')
            return gsv.StitchedPano(Image.new('RGB', (w, h), (5, 5, 5)), 0, False)

        stub_seams(monkeypatch, fetch=alternating)
        counts = rp.refetch_store(str(tmp_path), [{'pano_id': p} for p in ids])

        assert 'stop_reason' not in counts
        assert counts['replaced'] == n // 2

    def test_sample_bounds_the_candidates(self, tmp_path, monkeypatch):
        ids = ['p%02d%s' % (i, 'X' * 17) for i in range(6)]
        for pano_id in ids:
            store_with_pano(tmp_path, pano_id)
        fetched = stub_seams(monkeypatch)

        rp.refetch_store(str(tmp_path), [{'pano_id': p} for p in ids], sample=2)

        assert len(fetched) == 2

    def test_the_ledger_is_appended_not_rewritten(self, tmp_path, monkeypatch):
        ledger = tmp_path / rp.LEDGER_FILENAME
        ledger.write_text('pano_id,status\npreexisting,gone\n')
        store_with_pano(tmp_path)
        stub_seams(monkeypatch)

        rp.refetch_store(str(tmp_path), [{'pano_id': PANO}])

        rows = list(csv.reader(ledger.read_text().splitlines()))
        assert rows[0] == ['pano_id', 'status']
        assert ['preexisting', 'gone'] in rows
        assert [PANO, 'replaced'] in rows


# --- what the re-fetch actually recovered -----------------------------------------------------------------

class TestMeasureRecovery:
    """The measurement the whole re-download decision turns on, and the reason `--measure` exists.

    The trick is the horizon band. CBK served those rows at full size both before and after the fix, so
    whatever `mae_old_vs_new` reads there is our own JPEG round-trip and nothing else - a per-panorama
    noise floor, measured on the same encoder. The bottom band's figure minus that is the recovered detail.
    Without the control there is no way to tell 0.4 MAE of recovered detail from 0.4 MAE of re-encoding.
    """

    def synthetic_pair(self, height=6656, degrade_bottom=True):
        """(old, new) panoramas where the bottom band of `old` is a 2x upscale, as `fover` produced.

        Narrow on purpose - the bands are horizontal strips, so width costs memory and proves nothing.
        """
        width = 64
        rng = np.random.default_rng(1973)
        truth = rng.integers(0, 255, size=(height, width, 3), dtype=np.uint8)
        new = Image.fromarray(truth, 'RGB')
        bottom_top, bottom_bottom = rp.band_pixel_rows(height)[0]
        old = new.copy()
        if degrade_bottom:
            strip = new.crop((0, bottom_top, width, bottom_bottom))
            halved = strip.resize((max(1, width // 2), max(1, strip.height // 2)), Image.LANCZOS)
            old.paste(halved.resize(strip.size, Image.LANCZOS), (0, bottom_top))
        return old, new

    def test_a_degraded_bottom_band_shows_recovery_above_the_noise_floor(self):
        old, new = self.synthetic_pair()

        m = rp.measure_recovery(old, new)

        assert m['bottom']['mae_old_vs_new'] > m['horizon']['mae_old_vs_new']
        assert m['recovered_above_noise'] > 0

    def test_an_undegraded_panorama_shows_no_recovery(self):
        """Discrimination: if this passed too, the metric would just be measuring noise."""
        old, new = self.synthetic_pair(degrade_bottom=False)

        m = rp.measure_recovery(old, new)

        assert m['bottom']['mae_old_vs_new'] == 0
        assert m['recovered_above_noise'] == 0

    def test_it_reports_the_band_pixel_rows_it_measured(self):
        old, new = self.synthetic_pair()

        m = rp.measure_recovery(old, new)

        assert m['bottom']['rows_px'] == [4608, 6656]
        assert m['horizon']['rows_px'] == [2048, 4608]

    def test_the_halving_reference_is_larger_at_the_horizon_than_at_the_poles_on_real_bytes(self):
        """The oversampling argument, re-measured through this function rather than restated: `fover`
        halved the rows where halving costs least. Uses the committed full-resolution tile pair, which is
        real CBK imagery from a polar row and a horizon row of the same Seattle panorama."""
        polar = np.asarray(Image.open(os.path.join(FIXTURES, 'z5_nofover_4_2.jpg')).convert('L'),
                           dtype=np.float32)
        horizon = np.asarray(Image.open(os.path.join(FIXTURES, 'z5_full_8_10.jpg')).convert('L'),
                             dtype=np.float32)

        polar_cost = abs(polar - rp._halve_and_restore(polar)).mean()
        horizon_cost = abs(horizon - rp._halve_and_restore(horizon)).mean()

        assert horizon_cost > polar_cost

    def test_the_committed_fover_pair_is_what_this_metric_is_calibrated_against(self):
        """Real bytes, one parameter apart: the 256 body CBK served with `fover` and the 512 it serves
        without. Upscaling the first is exactly what the old stitcher did, so this is the per-tile version
        of what a stored polar band lost - and it is small, which is finding 5 of the report arriving
        again through a different door."""
        fover = Image.open(os.path.join(FIXTURES, 'z5_fover2_4_2.jpg')).convert('L')
        genuine = Image.open(os.path.join(FIXTURES, 'z5_nofover_4_2.jpg')).convert('L')
        assert fover.size == (256, 256) and genuine.size == (512, 512)

        upscaled = np.asarray(fover.resize(genuine.size, Image.LANCZOS), dtype=np.float32)
        truth = np.asarray(genuine, dtype=np.float32)

        assert 0 < abs(upscaled - truth).mean() < 2.0

    def test_an_unswept_geometry_is_not_measured_rather_than_measured_wrongly(self):
        old = new = Image.new('RGB', (64, 1024), (10, 10, 10))

        assert rp.measure_recovery(old, new) is None

    def test_a_size_mismatch_is_not_measured(self):
        assert rp.measure_recovery(Image.new('RGB', (64, 6656)), Image.new('RGB', (64, 8192))) is None

    def test_the_measurement_reads_the_stored_frame_before_the_swap_replaces_it(self, tmp_path,
                                                                                monkeypatch):
        """One JSON object per line, and - the part that matters - the OLD bytes are what it compared
        against.

        Asserting only that the keys are present is not enough: a version that measured the fresh frame
        against itself would still write a well-formed record, with every figure a confident zero, and the
        pilot would report that re-fetching recovers nothing. So the record has to carry the same non-zero
        recovery the direct call does.
        """
        store_with_pano(tmp_path)
        old, new = self.synthetic_pair()
        expected = rp.measure_recovery(old, new)
        assert expected['recovered_above_noise'] > 0, 'the fixture must have something to recover'

        monkeypatch.setattr(gsv, 'resolve_zoom_and_dims', lambda info: (64, 6656, 5))
        monkeypatch.setattr(gsv, 'frame_covers_pano', lambda *a: True)
        monkeypatch.setattr(gsv, 'fetch_pano_image',
                            lambda p, w, h, z: gsv.StitchedPano(new, 0, False))
        monkeypatch.setattr(Image, 'open', lambda *a, **k: old)

        rp.refetch_store(str(tmp_path), [{'pano_id': PANO}], measure=True)

        lines = (tmp_path / rp.MEASUREMENTS_FILENAME).read_text().strip().split('\n')
        record = json.loads(lines[0])
        assert record['pano_id'] == PANO
        assert record['recovered_above_noise'] == expected['recovered_above_noise']
        assert record['bottom']['mae_old_vs_new'] == expected['bottom']['mae_old_vs_new']

    def test_a_swap_that_fails_after_measuring_leaves_no_record(self, tmp_path, monkeypatch):
        """The record is computed before the swap (it needs the old bytes) but must be kept only if the
        swap lands. A save that raises - a full store, the case atomic_output_path exists for - leaves the
        panorama unledgered, so the next run fetches and measures it again; a record kept from the failed
        attempt would make that panorama count twice in the pilot."""
        store_with_pano(tmp_path)
        old, new = self.synthetic_pair()

        def half_written_save(target, *args, **kwargs):
            with open(target, 'wb') as f:
                f.write(b'\xff\xd8truncated')
            raise OSError('store went away mid-write')

        new.save = half_written_save
        monkeypatch.setattr(gsv, 'resolve_zoom_and_dims', lambda info: (64, 6656, 5))
        monkeypatch.setattr(gsv, 'frame_covers_pano', lambda *a: True)
        monkeypatch.setattr(gsv, 'fetch_pano_image', lambda p, w, h, z: gsv.StitchedPano(new, 0, False))
        monkeypatch.setattr(Image, 'open', lambda *a, **k: old)

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': PANO}], measure=True)

        assert counts['transient_failures'] == 1
        assert not (tmp_path / rp.MEASUREMENTS_FILENAME).exists()

    def test_measurements_are_written_as_each_swap_lands_not_at_the_end(self, tmp_path, monkeypatch):
        """--measure is the mode that doubles peak memory, so an OOM kill is the likeliest way a pilot dies,
        and a record held until the run's `finally` dies with it. Asserted from inside the second panorama's
        fetch: by then the first one's line must already be on disk."""
        ids = ['aaBBccDDeeFFggHHiiJJ', 'zzYYxxWWvvUUttSSrrQQ']
        for pano_id in ids:
            store_with_pano(tmp_path, pano_id)
        old, new = self.synthetic_pair()
        lines_seen_by_second_fetch = []

        def fetch(p, w, h, z):
            path = tmp_path / rp.MEASUREMENTS_FILENAME
            lines_seen_by_second_fetch.append(len(path.read_text().splitlines()) if path.exists() else 0)
            return gsv.StitchedPano(new.copy(), 0, False)

        monkeypatch.setattr(gsv, 'resolve_zoom_and_dims', lambda info: (64, 6656, 5))
        monkeypatch.setattr(gsv, 'frame_covers_pano', lambda *a: True)
        monkeypatch.setattr(gsv, 'fetch_pano_image', fetch)
        monkeypatch.setattr(Image, 'open', lambda *a, **k: old.copy())   # one per `with`, so each closes its own

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': p} for p in ids], measure=True)

        assert counts['replaced'] == 2
        assert lines_seen_by_second_fetch == [0, 1]
        assert len((tmp_path / rp.MEASUREMENTS_FILENAME).read_text().splitlines()) == 2


# --- the band table, against the sweep it came from --------------------------------------------------------

class TestWorklistGeneration:
    """reports/scripts/pano_y_histogram.py --write-worklist, and the round trip into this tool.

    The generator and the consumer are in different directories and were written for different audiences
    (a study, and an ops tool), which is exactly the seam where a column rename goes unnoticed. So the
    assertions here run one through the other rather than pinning the CSV's text.
    """

    def cvmetadata(self, pano_id, pano_y, height=8192, width=16384, label_type_id=1):
        return {'pano_id': pano_id, 'pano_x': 10, 'pano_y': pano_y,
                'pano_width': width, 'pano_height': height, 'label_type_id': label_type_id}

    def test_only_panoramas_with_a_bottom_band_label_are_listed(self, tmp_path):
        import pano_y_histogram as h

        a = h.analyse([self.cvmetadata('inTheBandAAAAAAAAAAAA', 6000),
                       self.cvmetadata('fullResBBBBBBBBBBBBBB', 4000),
                       self.cvmetadata('atTheEdgeCCCCCCCCCCCC', 5632)])
        path = str(tmp_path / 'w.csv.gz')
        h.write_worklist(path, a['panos_with_bottom_band_label'])

        assert [r['pano_id'] for r in rp.read_worklist(path)] == ['inTheBandAAAAAAAAAAAA',
                                                                 'atTheEdgeCCCCCCCCCCCC']

    def test_the_worklist_reads_back_through_the_tool_with_its_frame_intact(self, tmp_path):
        import pano_y_histogram as h

        a = h.analyse([self.cvmetadata('inTheBandAAAAAAAAAAAA', 6000, height=6656, width=13312)])
        path = str(tmp_path / 'w.csv.gz')
        h.write_worklist(path, a['panos_with_bottom_band_label'])

        assert rp.read_worklist(path) == [{'pano_id': 'inTheBandAAAAAAAAAAAA',
                                           'width': 13312, 'height': 6656}]

    def test_labels_on_one_panorama_are_counted_and_the_deepest_is_kept(self, tmp_path):
        import pano_y_histogram as h

        a = h.analyse([self.cvmetadata('inTheBandAAAAAAAAAAAA', 6000),
                       self.cvmetadata('inTheBandAAAAAAAAAAAA', 7500),
                       self.cvmetadata('inTheBandAAAAAAAAAAAA', 5700)])

        entry = a['panos_with_bottom_band_label']['inTheBandAAAAAAAAAAAA']
        assert entry['band_labels'] == 3
        assert entry['min_pano_y'] == 5700

    def test_it_is_written_in_a_deterministic_order(self, tmp_path):
        """Deepest-first by min_pano_y, then pano_id, so the committed artifact is stable and diffs cleanly
        between regenerations. That is all the order is for: refetch_panos.py shuffles its candidates (see
        TestRefetchStore), so nothing about processing priority follows from it."""
        import pano_y_histogram as h

        a = h.analyse([self.cvmetadata('shallowAAAAAAAAAAAAAA', 5700),
                       self.cvmetadata('deepestBBBBBBBBBBBBBB', 8000),
                       self.cvmetadata('middleCCCCCCCCCCCCCCC', 6800)])
        path = str(tmp_path / 'w.csv.gz')
        h.write_worklist(path, a['panos_with_bottom_band_label'])

        assert [r['pano_id'] for r in rp.read_worklist(path)] == ['deepestBBBBBBBBBBBBBB',
                                                                  'middleCCCCCCCCCCCCCCC',
                                                                  'shallowAAAAAAAAAAAAAA']

    def test_photospheres_without_a_frame_never_reach_the_worklist(self, tmp_path):
        """The 1,756 Seattle records with negative pano_y and no dimensions are third-party photospheres
        that never went through the CBK tile path. Binning them would put ids in the work-list that this
        tool would then spend two requests each discovering are not GSV panoramas at all."""
        import pano_y_histogram as h

        rows = [{'pano_id': 'photosphereAAAAAAAAAA', 'pano_y': -720, 'pano_x': 5}]
        a = h.analyse(rows)

        assert a['skipped_no_pano_dimensions'] == 1
        assert a['panos_with_bottom_band_label'] == {}

    def test_write_worklist_leaves_the_dated_histogram_artifact_untouched(self, tmp_path, monkeypatch):
        """--write-worklist implies --no-analysis. The histogram is a measurement dated 2026-08-07 and quoted
        by date in the report; a work-list is regenerated whenever a city's labelling moves on. Before the
        implication, the two flags had to be remembered together, and forgetting the second rewrote the
        dated artifact with today's data."""
        import pano_y_histogram as h

        monkeypatch.setattr(h, 'fetch', lambda city: [self.cvmetadata('inTheBandAAAAAAAAAAAA', 6000)])
        monkeypatch.setattr(h, 'DATA', str(tmp_path / 'histogram.json'))
        monkeypatch.setattr(h, 'FIGURE', str(tmp_path / 'histogram.png'))
        monkeypatch.setattr(h, 'worklist_path', lambda city: str(tmp_path / 'w.csv.gz'))

        assert h.main(['sidewalk-test.example.edu', '--write-worklist']) == 0

        assert [r['pano_id'] for r in rp.read_worklist(str(tmp_path / 'w.csv.gz'))] == \
            ['inTheBandAAAAAAAAAAAA']
        assert not (tmp_path / 'histogram.json').exists()
        assert not (tmp_path / 'histogram.png').exists()

    def test_the_count_the_histogram_reports_is_the_length_of_the_worklist(self):
        """The report's headline (7,914 of Seattle's 105,181) and the file a pass consumes must be the same
        population - the count changed from len(set) to len(dict) when the ids started being carried."""
        import pano_y_histogram as h

        a = h.analyse([self.cvmetadata('inTheBandAAAAAAAAAAAA', 6000),
                       self.cvmetadata('inTheBandAAAAAAAAAAAA', 7000),
                       self.cvmetadata('alsoInBandBBBBBBBBBBB', 6100),
                       self.cvmetadata('fullResCCCCCCCCCCCCCC', 4000)])
        s = h.summarise('sidewalk-test.example.edu', a)

        assert s['panos_with_bottom_band_label'] == len(a['panos_with_bottom_band_label']) == 2


class TestBandTableMatchesTheSweep:
    """The band lives in three files now: the swept row maps, the label histogram, and this tool. They are
    one measurement read three ways, so a re-capture that moved the band must fail here rather than leaving
    a repair pass measuring the wrong strip."""

    def test_it_matches_the_full_grid_sweeps(self):
        with open(os.path.join(FIXTURES, 'fover_band_map.json')) as f:
            bands = json.load(f)['bands']

        for label, height in (('Seattle 2022', 8192), ('Sydney 2014', 6656)):
            row_map = bands[label]['row_map']
            full = [i for i, c in enumerate(row_map) if c == '2']
            assert rp.BAND_ROWS[height] == (full[0], full[-1], len(row_map)), label

    def test_it_matches_the_label_histogram(self):
        import pano_y_histogram

        assert rp.BAND_ROWS == pano_y_histogram.BAND_ROWS

    def test_the_bottom_band_starts_where_the_full_resolution_band_ends(self):
        for height in rp.BAND_ROWS:
            (bottom_top, bottom_end), (_h_top, horizon_end) = rp.band_pixel_rows(height)
            assert bottom_top == horizon_end
            assert bottom_end == height


# --- the command line -------------------------------------------------------------------------------------
#
# Everything above drives refetch_store() and the decision functions directly, which is the right level for
# the gates. It leaves the whole CLI surface - build_parser, configure_logging, _print_summary, main -
# unexecuted by any test, and that is not a cosmetic gap on a tool of this shape: an operator only ever
# reaches the gates THROUGH main, so a flag wired to the wrong keyword, or a default that does not match its
# help text, produces a confident run that repairs the wrong thing. `main(argv)` exists precisely so this can
# be driven in-process (#52.1); nothing here shells out.

class TestTheCommandLineSurface:

    def worklist(self, tmp_path, rows=(PANO + ',13312,6656',)):
        path = tmp_path / 'work.csv'
        path.write_text('pano_id,width,height\n' + '\n'.join(rows) + '\n', encoding='utf8')
        return str(path)

    def test_a_source_is_required(self, capsys):
        """--worklist and --from-store are a required mutually exclusive group. Without the `required`,
        a forgotten flag would walk nothing and report a clean run over zero panoramas."""
        with pytest.raises(SystemExit) as excinfo:
            rp.build_parser().parse_args(['/store'])

        assert excinfo.value.code == 2
        assert 'required' in capsys.readouterr().err

    def test_the_two_sources_are_mutually_exclusive(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            rp.build_parser().parse_args(['/store', '--worklist', 'w.csv', '--from-store'])

        assert excinfo.value.code == 2
        assert 'not allowed with' in capsys.readouterr().err

    def test_the_defaults_are_the_conservative_ones(self):
        """Every default here is a refusal to do something surprising, so a silent change to one is a
        behaviour change on a tool that overwrites irreplaceable imagery."""
        args = rp.build_parser().parse_args(['/store', '--from-store'])

        assert args.dry_run is False           # not a dry-run tool by default, but every gate still applies
        assert args.allow_dims_change is False  # re-framing is a different decision from recovering detail
        assert args.measure is False
        assert args.sample is None and args.max_panos is None and args.max_runtime is None
        assert args.min_pano_interval == 0.0
        assert args.max_black == rp.MAX_BLACK_FRACTION
        assert args.fixed_after == rp._parse_fixed_after(rp.DEFAULT_FIXED_AFTER)

    def test_a_malformed_fixed_after_is_rejected_at_parse_time(self, capsys):
        """--fixed-after decides which stored files are considered already repaired, so a value argparse
        cannot read must stop the run rather than fall back to a default that sweeps the wrong set."""
        with pytest.raises(SystemExit) as excinfo:
            rp.build_parser().parse_args(['/store', '--from-store', '--fixed-after', '19th of August'])

        assert excinfo.value.code == 2
        assert 'YYYY-MM-DD' in capsys.readouterr().err

    def test_a_missing_store_stops_before_anything_is_opened(self, tmp_path, monkeypatch):
        no_seams(monkeypatch)

        with pytest.raises(SystemExit) as excinfo:
            rp.main([str(tmp_path / 'not-a-store'), '--from-store'])

        assert 'No such store' in str(excinfo.value)

    def test_a_dry_run_reports_and_writes_nothing(self, tmp_path, monkeypatch, capsys):
        """The end-to-end path an operator uses first, through main rather than around it."""
        no_seams(monkeypatch)
        stored = store_with_pano(tmp_path)
        before = open(stored, 'rb').read()

        assert rp.main([str(tmp_path), '--worklist', self.worklist(tmp_path), '--dry-run']) == 0

        out = capsys.readouterr().out
        assert 'Considering 1 panorama(s)' in out
        assert 'would_fetch' in out
        assert open(stored, 'rb').read() == before
        assert not os.path.exists(os.path.join(str(tmp_path), rp.LEDGER_FILENAME))
        # "writes nothing" includes the log file: a RotatingFileHandler creates its file on construction.
        assert not os.path.exists(os.path.join(str(tmp_path), rp.LOG_FILENAME))

    def test_from_store_walks_the_store_instead_of_a_worklist(self, tmp_path, monkeypatch, capsys):
        no_seams(monkeypatch)
        store_with_pano(tmp_path)

        assert rp.main([str(tmp_path), '--from-store', '--dry-run']) == 0

        assert 'Considering 1 panorama(s) from the store' in capsys.readouterr().out

    def test_it_exits_zero_when_nothing_went_wrong(self, tmp_path, monkeypatch, capsys):
        """`gone`, `absent` and friends are this tool working correctly, not a failure - exiting nonzero on
        them would make a cron run cry wolf for the expected case."""
        no_seams(monkeypatch)
        # No image on disk: `absent`, which costs zero requests.
        assert rp.main([str(tmp_path), '--worklist', self.worklist(tmp_path)]) == 0
        assert 'absent' in capsys.readouterr().out

    def test_frame_shrank_exits_zero_and_is_in_the_summary(self, tmp_path, monkeypatch, capsys):
        """#181: Google answered; nothing is wrong with the network, the store or the request."""
        store_with_pano(tmp_path)
        stub_seams(monkeypatch, covers=SHRANK)

        assert rp.main([str(tmp_path), '--worklist', self.worklist(tmp_path)]) == 0

        out = capsys.readouterr().out
        assert 'frame_shrank' in out and PANO in out
        assert 'transient_failures' not in out
        assert not os.path.exists(str(tmp_path / rp.LEDGER_FILENAME)) or \
            open(str(tmp_path / rp.LEDGER_FILENAME)).read().strip() == 'pano_id,status'

    def test_it_exits_one_when_a_fetch_came_back_undersized(self, tmp_path, monkeypatch, capsys):
        """The tripwire has to reach cron: an undersized body means the CBK request is costing resolution
        again, which is a bug to fix before the pass is worth running."""
        store_with_pano(tmp_path)
        stub_seams(monkeypatch, fetch=lambda p, w, h, z: gsv.StitchedPano(
            Image.new('RGB', (w, h), (1, 2, 3)), 320, False))

        assert rp.main([str(tmp_path), '--worklist', self.worklist(tmp_path)]) == 1

        out = capsys.readouterr().out
        assert 'undersized' in out
        assert 'check the CBK request parameters' in out

    def test_a_dry_run_logs_to_stderr_without_opening_a_file(self, tmp_path, capsys):
        rp.configure_logging(None)
        logging.error('dry-run line')

        err = capsys.readouterr().err
        assert 'dry-run line' in err
        assert 'logging to stderr' not in err   # not the fallback path, so no warning either
        assert list(tmp_path.iterdir()) == []

    def test_it_exits_one_when_a_failure_was_transient(self, tmp_path, monkeypatch, capsys):
        """The other half of the same rule: a transient failure is unledgered and will retry, so cron
        should say something is wrong with the network or the store."""
        store_with_pano(tmp_path)

        def explode(pano_info):
            raise OSError('connection reset')

        stub_seams(monkeypatch, resolve=explode)

        assert rp.main([str(tmp_path), '--worklist', self.worklist(tmp_path)]) == 1

        out = capsys.readouterr().out
        assert 'transient_failures' in out
        assert 'no panorama was lost' in out

    def test_the_summary_names_an_early_stop(self, capsys):
        rp._print_summary({'replaced': 3, 'absent': 1, 'would_fetch': 2, 'skipped_ledgered': 4,
                           'stop_reason': 'max-runtime'})

        out = capsys.readouterr().out
        assert 'replaced' in out and 'absent' in out
        assert 'would_fetch' in out and 'skipped_ledgered' in out
        assert 'stopped early: max-runtime' in out

    def test_the_summary_omits_outcomes_that_did_not_happen(self, capsys):
        """A column of zeroes reads as "we checked and it was fine" for gates that never ran."""
        rp._print_summary({'replaced': 1})

        out = capsys.readouterr().out
        assert 'replaced' in out
        assert 'too_black' not in out and 'frame_grew' not in out

    def test_the_pano_interval_throttles_between_fetches(self, tmp_path, monkeypatch):
        """One panorama is ~512 tile requests, so this is the only throttle that matters on a sweep that
        would otherwise ask Google for 4.0M tiles as fast as it can. Asserted on the sleep that is
        requested rather than by wall clock, so the test costs nothing and cannot flake."""
        slept = []
        monkeypatch.setattr(rp.time, 'sleep', slept.append)
        store_with_pano(tmp_path, 'aaBBccDDeeFFggHHiiJJ')
        store_with_pano(tmp_path, 'zzYYxxWWvvUUttSSrrQQ')
        stub_seams(monkeypatch)

        rp.refetch_store(str(tmp_path), rp.walk_store(str(tmp_path)), min_pano_interval=30)

        # One gap for two panoramas: the interval is between fetch STARTS, so the first does not wait.
        assert len(slept) == 1
        assert 0 < slept[0] <= 30

    def test_a_generous_runtime_budget_does_not_stop_the_run(self, tmp_path, monkeypatch):
        """The other side of the max-runtime branch: a budget that is set but not spent must not read as
        expired, or every budgeted run would repair exactly nothing and report a clean stop."""
        store_with_pano(tmp_path)
        stub_seams(monkeypatch)

        counts = rp.refetch_store(str(tmp_path), rp.walk_store(str(tmp_path)), max_runtime_minutes=10_000)

        assert counts['replaced'] == 1
        assert not counts.get('stop_reason')

    def test_a_ledger_it_cannot_chmod_is_still_written(self, tmp_path, monkeypatch):
        """A concurrent run on the shared store may own the ledger file; their file, their modes. Losing
        that race must not cost this run its record of what it just did."""
        real_chmod = os.chmod

        def refuse_only_the_ledger(path, mode, *args, **kwargs):
            # Narrow on purpose: atomic_output_path chmods the swapped file too, and refusing that as well
            # would make this pass for the wrong reason - the swap failing, not the chmod being tolerated.
            if os.path.basename(str(path)) == rp.LEDGER_FILENAME:
                raise OSError('not the owner')
            return real_chmod(path, mode, *args, **kwargs)

        monkeypatch.setattr(rp.os, 'chmod', refuse_only_the_ledger)
        store_with_pano(tmp_path)
        stub_seams(monkeypatch)

        counts = rp.refetch_store(str(tmp_path), rp.walk_store(str(tmp_path)))

        assert counts['replaced'] == 1
        assert 'replaced' in (tmp_path / rp.LEDGER_FILENAME).read_text(encoding='utf8')

    def test_an_unmeasurable_swap_still_happens(self, tmp_path, monkeypatch):
        """measure_recovery returns None when the frame has no band to compare (an unrecognised height).
        --measure is instrumentation, so a panorama it cannot measure must still be repaired - the
        alternative silently narrows a pilot to the shapes the metric happens to understand."""
        monkeypatch.setattr(rp, 'measure_recovery', lambda old, new: None)
        stored = store_with_pano(tmp_path)
        before = open(stored, 'rb').read()
        stub_seams(monkeypatch)

        counts = rp.refetch_store(str(tmp_path), rp.walk_store(str(tmp_path)), measure=True)

        assert counts['replaced'] == 1
        assert open(stored, 'rb').read() != before
        assert not os.path.exists(os.path.join(str(tmp_path), rp.MEASUREMENTS_FILENAME))

    @posix_only
    def test_a_new_refetch_log_gets_group_write(self, tmp_path, umask_077):
        """Like scrape.log: the next lab account to run a repair appends to the same file (#247)."""
        os.chmod(tmp_path, 0o2770)

        rp.configure_logging(os.path.join(str(tmp_path), rp.LOG_FILENAME))

        assert os.stat(tmp_path / rp.LOG_FILENAME).st_mode & 0o777 == 0o660

    def test_logging_lands_on_the_store_not_the_cwd(self, tmp_path):
        """Same reason DownloadRunner puts scrape.log on the store: under cron the CWD is wherever the
        process happened to start, which is nowhere anyone looks."""
        root = logging.getLogger()
        before = list(root.handlers)
        try:
            rp.configure_logging(os.path.join(str(tmp_path), rp.LOG_FILENAME))
            logging.error('a line that must be findable later')
            for handler in root.handlers:
                handler.flush()

            assert 'findable later' in (tmp_path / rp.LOG_FILENAME).read_text(encoding='utf8')
        finally:
            for handler in list(root.handlers):
                if handler not in before:
                    handler.close()
                    root.removeHandler(handler)

    def test_an_unopenable_log_falls_back_to_stderr_rather_than_killing_the_run(self, tmp_path, capsys):
        """A read-only store must not cost a repair pass. The warning has to reach stderr, though - a
        silent fallback is how someone later concludes the run never happened."""
        root = logging.getLogger()
        before = list(root.handlers)
        unopenable = tmp_path / 'refetch.log'
        unopenable.mkdir()    # a directory where the handler wants a file
        try:
            rp.configure_logging(str(unopenable))

            assert 'logging to stderr' in capsys.readouterr().err
        finally:
            for handler in list(root.handlers):
                if handler not in before:
                    handler.close()
                    root.removeHandler(handler)


# --- the #115 display copy across a repair ----------------------------------------------------------------

class TestTheDisplayCopyFollowsTheSwap:
    """A swap that leaves the sidecar behind is silently wrong FOR EVER, and that is the whole point.

    Every gate above refuses a swap that changes the frame, so a stale copy keeps exactly the width its name
    promises, and downscale_panos' sweep - which judges from headers, because a decode per panorama is the
    cost it exists to avoid - reads it as current on every later pass. The viewer would go on serving a copy
    cut from precisely the imagery this pass was run to replace. Asserted on the copy's PIXELS, not on its
    size or its mtime: at the right size with the wrong content is the only failure that can happen here.

    NEVER CREATE, ALWAYS REFRESH (2026-09-09). common.WRITE_DISPLAY_COPIES is off, so this is the one place
    in the repo that still writes a sidecar without a human asking - and only where one already exists. The
    asymmetry is deliberate and is what the first three tests pin: the switch says stop making a new
    artifact, not start lying in the one already on the store. Do-nothing here would re-introduce the
    staleness the paragraph above describes, by choice, on precisely the panoramas this pass rewrites.

    A REWRITE THAT FAILS DELETES THE COPY (#122), for the same reason: the old copy would be stale at exactly
    the right size, while a missing one is what the sweep fills. That delete is the tool's one destructive
    step outside the swap, so it gets the battery's treatment - the refusal tests here and in
    TestRefetchPanoRefusals assert the copy survives every other path byte for byte, and the failed-rewrite
    tests assert the panorama and every bystander in the shard do.
    """

    CAP = 1024
    DIMS = (2048, 1024)
    OLD = (200, 20, 20)
    NEW = (10, 200, 10)      # what stub_seams' default fetch returns

    @pytest.fixture
    def small_cap(self, monkeypatch):
        """The production cap, read at call time, so refetch_panos sees it without threading a parameter."""
        monkeypatch.setattr(common, 'DOWNSCALED_MAX_WIDTH', self.CAP)

    @pytest.fixture
    def copies_on(self, monkeypatch):
        """What flipping common.WRITE_DISPLAY_COPIES back to True would do, and nothing else."""
        monkeypatch.setattr(common, 'WRITE_DISPLAY_COPIES', True)

    def sidecar_path(self, pano_path):
        return common.downscaled_sidecar_path(pano_path, self.CAP)

    def store(self, tmp_path, dims=None, with_sidecar=True):
        """A fover-era panorama plus the display copy a nightly run or the sweep would have left beside it."""
        dims = dims or self.DIMS
        path = store_with_pano(tmp_path, dims=dims, color=self.OLD)
        sidecar = self.sidecar_path(path)
        if with_sidecar and dims[0] > self.CAP:
            Image.new('RGB', (self.CAP, self.CAP * dims[1] // dims[0]), self.OLD).save(sidecar, 'JPEG')
        return path, sidecar

    def swap(self, tmp_path, monkeypatch, dims=None, **kwargs):
        stub_seams(monkeypatch, **kwargs)
        return rp.refetch_pano(str(tmp_path), {'pano_id': PANO}, dims or self.DIMS,
                               rp.MAX_BLACK_FRACTION, False, [])

    def assert_copy_shows(self, sidecar, color):
        with Image.open(sidecar) as copy:
            assert copy.size == (self.CAP, self.CAP // 2)
            for xy in ((10, 10), (self.CAP // 2, self.CAP // 4), (self.CAP - 10, self.CAP // 2 - 10)):
                assert copy.getpixel(xy) == pytest.approx(color, abs=8)

    @pytest.mark.parametrize('switch', [False, True])
    def test_a_swap_rewrites_the_copy_from_the_NEW_imagery(self, tmp_path, monkeypatch, small_cap, switch):
        """An EXISTING copy is refreshed under BOTH settings of the switch.

        Parametrized rather than pinned at the shipped False, because `not SWITCH and not exists(...)` has
        four cells and the other three tests cover only three of them. The missing one was (on, present) -
        the ordinary nightly case the day the switch is flipped back - and `and` short-circuits, so
        os.path.exists is not even called when the switch is on. Without this arm,
        `if exists(...) == WRITE_DISPLAY_COPIES: return` reproduces every other pinned cell exactly and
        silently stops refreshing the moment somebody re-enables the feature.
        """
        monkeypatch.setattr(common, 'WRITE_DISPLAY_COPIES', switch)
        pano, sidecar = self.store(tmp_path)
        self.assert_copy_shows(sidecar, self.OLD)

        assert self.swap(tmp_path, monkeypatch) == 'replaced'

        self.assert_copy_shows(sidecar, self.NEW)
        assert list((tmp_path / PANO[:2]).glob('*.part')) == []

    def test_a_swap_creates_no_copy_where_there_was_none(self, tmp_path, monkeypatch, small_cap):
        """The other half of never-create-always-refresh, and what production does tonight.

        Discriminates the guard from NO guard at all, which passes every other test in this class while
        quietly seeding sidecars across a store nobody wants them on. (The opposite mutation, a bare
        `if not WRITE_DISPLAY_COPIES: return`, is over-determined - it also fails the refresh test above,
        the failed-write test, the measurement-ordering test and the reads-as-current test - so this test is
        the only one that pins the create half.)
        """
        pano, sidecar = self.store(tmp_path, with_sidecar=False)
        assert not os.path.exists(sidecar)

        assert self.swap(tmp_path, monkeypatch) == 'replaced'

        assert not os.path.exists(sidecar)
        assert sorted(os.listdir(tmp_path / PANO[:2])) == [PANO + '.jpg']

    def test_a_swap_writes_the_copy_a_store_was_missing_when_the_switch_is_on(self, tmp_path, monkeypatch,
                                                                             small_cap, copies_on):
        """A repair pass over a store that predates #115 leaves it no worse off than the sweep would.

        Kept for the day the switch is flipped back; it is the only case the switch actually changes here.
        """
        pano, sidecar = self.store(tmp_path, with_sidecar=False)
        assert not os.path.exists(sidecar)

        assert self.swap(tmp_path, monkeypatch) == 'replaced'

        self.assert_copy_shows(sidecar, self.NEW)

    def test_a_panorama_under_the_cap_gets_no_copy(self, tmp_path, monkeypatch, small_cap, copies_on):
        """copies_on, so this pins write_downscaled_sidecar's own <= cap check through the refetch path
        rather than being satisfied by the switch. with_sidecar spelled out: store() seeds one only when
        dims[0] > CAP, so passing a narrow frame silently produced no sidecar either way."""
        narrow = (self.CAP, self.CAP // 2)
        pano, sidecar = self.store(tmp_path, dims=narrow, with_sidecar=False)

        assert self.swap(tmp_path, monkeypatch, dims=narrow) == 'replaced'

        assert not os.path.exists(sidecar)
        assert sorted(os.listdir(tmp_path / PANO[:2])) == [PANO + '.jpg']

    @pytest.mark.parametrize('outcome, seams', [
        ('gone', dict(resolve=lambda info: None)),
        ('frame_grew', dict(covers=False)),
        ('frame_shrank', dict(covers=SHRANK)),
        ('upscaled', dict(fetch=lambda p, w, h, z: gsv.StitchedPano(
            Image.new('RGB', (w, h), (1, 2, 3)), 0, True))),
        ('undersized', dict(fetch=lambda p, w, h, z: gsv.StitchedPano(
            Image.new('RGB', (w, h), (1, 2, 3)), 7, False))),
        ('too_black', dict(fetch=lambda p, w, h, z: gsv.StitchedPano(
            Image.new('RGB', (w, h), (0, 0, 0)), 0, False))),
    ])
    def test_every_refusal_leaves_the_copy_byte_for_byte_alone(self, tmp_path, monkeypatch, small_cap,
                                                               outcome, seams):
        """The sidecar joins the property this whole file exists for: only `replaced` touches the store.

        A refusal that rewrote the copy would be worse than useless - it would replace a copy of the stored
        imagery with a copy of imagery the tool had just decided was not good enough to keep.
        """
        pano, sidecar = self.store(tmp_path)
        before = open(sidecar, 'rb').read()
        pano_before = open(pano, 'rb').read()

        assert self.swap(tmp_path, monkeypatch, **seams) == outcome

        assert open(sidecar, 'rb').read() == before
        assert open(pano, 'rb').read() == pano_before

    # --- a rewrite that fails after the swap has landed (#122) ---------------------------------------------

    OTHER = PANO[:2] + 'otherPanoBBBBBBBBBB'   # a second panorama in the same shard

    def plant_bystanders(self, tmp_path, pano):
        """Everything in the shard the #122 delete must NOT touch, with its bytes: the panorama itself is
        checked separately (its bytes legitimately change - it was just replaced)."""
        shard = tmp_path / PANO[:2]
        other = str(shard / (self.OTHER + '.jpg'))
        Image.new('RGB', (self.DIMS[0] // 64, self.DIMS[1] // 64), (1, 2, 3)).save(other, 'JPEG')
        paths = [
            common.downscaled_sidecar_path(pano, self.CAP // 2),     # this panorama's copy at ANOTHER cap
            other,                                                    # a neighbour's panorama ...
            self.sidecar_path(other),                                 # ... and its copy at THIS cap
            str(shard / (PANO + '.depth.npz')),                       # this panorama's depth artifact
        ]
        for i, path in enumerate(paths[2:], start=2):
            with open(path, 'wb') as f:
                f.write(b'bystander %d' % i)
        Image.new('RGB', (self.CAP // 2, self.CAP // 4), (4, 5, 6)).save(paths[0], 'JPEG')
        return {path: open(path, 'rb').read() for path in paths}

    def refuse_rewrite(self, monkeypatch):
        def refuse(image, pano_path, max_width=None, quality=None):
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(rp, 'write_downscaled_sidecar', refuse)

    def assert_pano_shows_new_imagery(self, pano):
        with Image.open(pano) as new_pano:
            assert new_pano.size == self.DIMS
            assert new_pano.getpixel((self.DIMS[0] // 2, self.DIMS[1] // 2)) == pytest.approx(self.NEW, abs=8)

    def test_a_copy_that_cannot_be_rewritten_is_deleted_and_the_swap_stands(self, tmp_path, monkeypatch,
                                                                            small_cap, caplog, capsys):
        """#122. Leaving the old copy is the one outcome nothing can ever repair: it has EXACTLY the
        dimensions the sweep expects, so sidecar_is_current reads it as current for ever and the viewer
        serves the imagery this pass replaced. Deleting it leaves a state the next sweep repairs, whenever one
        is run; until then the web app serves the native file.

        Still never fatal - the swap has landed, and raising would leave the panorama unledgered at ~512 tile
        requests to redo. The log line now reports a delete, not an instruction to `rm` by hand; and it goes
        to the log only, at WARNING, because the store is in a state the next sweep repairs and nothing is
        left for a person to do beyond running one (the docstring argues the channel and the level).

        Kills: no delete at all (the copy survives); a delete aimed at the panorama's path (the panorama is
        gone); a delete at a different cap (this cap's copy survives, or the .w512 bystander dies); a glob
        over the shard (a bystander dies); the delete logged at ERROR (#153 m7).
        """
        pano, sidecar = self.store(tmp_path)
        bystanders = self.plant_bystanders(tmp_path, pano)
        self.refuse_rewrite(monkeypatch)

        with caplog.at_level(logging.WARNING):
            outcome = self.swap(tmp_path, monkeypatch)

        assert outcome == 'replaced'
        self.assert_pano_shows_new_imagery(pano)           # the replacement really is on disk, untouched
        assert not os.path.exists(sidecar), 'a stale copy at the expected size is permanent; it must go'
        for path, before in bystanders.items():
            assert open(path, 'rb').read() == before, path
        assert sorted(os.listdir(tmp_path / PANO[:2])) == sorted(
            [PANO + '.jpg'] + [os.path.basename(p) for p in bystanders])
        (deleted,) = [r for r in caplog.records if 'deleted' in r.getMessage()]
        assert deleted.levelno == logging.WARNING
        assert 'downscale_panos.py' in deleted.getMessage() and PANO in deleted.getMessage()
        assert 'display copy' not in capsys.readouterr().out

    def test_after_the_delete_the_next_sweep_recreates_the_copy_from_the_NEW_imagery(
            self, tmp_path, monkeypatch, small_cap):
        """The reason to delete rather than leave: the failure becomes repairable by the next sweep, whenever
        one is run (nothing schedules it). Before #122 the same
        sequence ended with the sweep reporting the stale copy `current` and writing nothing, for ever."""
        pano, sidecar = self.store(tmp_path)
        self.refuse_rewrite(monkeypatch)
        assert self.swap(tmp_path, monkeypatch) == 'replaced'

        # The sweep writes through its own primitive (write_downscaled_sidecar_from_file), which the refusal
        # above never touched: the store "has space again".
        summary = downscale_panos.downscale_store(str(tmp_path), max_width=self.CAP)

        assert summary.written == 1
        self.assert_copy_shows(sidecar, self.NEW)

    def test_a_delete_that_also_fails_is_reported_on_both_channels_and_is_still_not_fatal(
            self, tmp_path, monkeypatch, small_cap, caplog, capsys):
        """The one case that still needs a person: the rewrite failed AND the stale copy could not be
        removed, so it is back to reading as current for ever. Both channels, naming the file - stdout for
        whoever is running the pass, the log for next week. Returning `replaced` regardless is the point:
        the swap landed and must be ledgered.

        Kills: a delete that lets its own exception escape (the swap would go unledgered); this case logged
        at WARNING along with the successful delete (#153 m7 - only the self-repairing case is demoted).
        """
        pano, sidecar = self.store(tmp_path)
        self.refuse_rewrite(monkeypatch)
        real_remove = os.remove

        def locked(path, *args, **kwargs):
            if os.path.abspath(path) == os.path.abspath(sidecar):
                raise PermissionError(13, 'Permission denied', path)
            return real_remove(path, *args, **kwargs)

        monkeypatch.setattr(os, 'remove', locked)
        with caplog.at_level(logging.ERROR):
            outcome = self.swap(tmp_path, monkeypatch)

        assert outcome == 'replaced'
        self.assert_pano_shows_new_imagery(pano)
        self.assert_copy_shows(sidecar, self.OLD)           # still there, and still stale
        out = capsys.readouterr().out
        (record,) = [r for r in caplog.records if os.path.basename(sidecar) in r.getMessage()]
        assert record.levelno == logging.ERROR
        assert os.path.basename(sidecar) in out
        assert 'downscale_panos.py' in out

    def test_a_failed_write_with_no_copy_to_replace_deletes_nothing(self, tmp_path, monkeypatch, small_cap,
                                                                     copies_on, caplog):
        """Switch on, no copy on the store, and the first write fails: there is nothing stale, so nothing to
        delete, and the missing copy is exactly what the sweep fills. Logged, not fatal, shard unchanged.

        Logged at WARNING, like the successful delete (#153 final F7): both are states the next sweep
        repairs, and ERROR is kept for the one a person has to clear."""
        pano, sidecar = self.store(tmp_path, with_sidecar=False)
        bystanders = self.plant_bystanders(tmp_path, pano)
        self.refuse_rewrite(monkeypatch)

        with caplog.at_level(logging.WARNING):
            assert self.swap(tmp_path, monkeypatch) == 'replaced'

        assert not os.path.exists(sidecar)
        for path, before in bystanders.items():
            assert open(path, 'rb').read() == before, path
        (record,) = [r for r in caplog.records if 'display copy not written' in r.getMessage()]
        assert record.levelno == logging.WARNING

    @pytest.mark.parametrize('outcome', ['absent', 'unreadable', 'not_affected', 'already_clean',
                                         'dims_changed', 'transient'])
    def test_no_zero_request_decision_or_transient_failure_touches_the_copy(self, tmp_path, monkeypatch,
                                                                            small_cap, outcome):
        """The refusals that never reach refetch_pano's gates, driven through the real run loop, with every
        write set to fail so that any path which reached the refresh would take the DELETE branch. The
        five fetch-side refusals are pinned by test_every_refusal_leaves_the_copy_byte_for_byte_alone and
        TestRefetchPanoRefusals."""
        record = {'pano_id': PANO}
        fixed_after = rp._parse_fixed_after(rp.DEFAULT_FIXED_AFTER)
        if outcome == 'absent':
            (tmp_path / PANO[:2]).mkdir()
            pano = str(tmp_path / PANO[:2] / (PANO + '.jpg'))
            Image.new('RGB', (self.CAP, self.CAP // 2), self.OLD).save(self.sidecar_path(pano), 'JPEG')
            sidecar = self.sidecar_path(pano)
        elif outcome == 'not_affected':
            pano, sidecar = self.store(tmp_path, dims=(3328, 1664))
        else:
            pano, sidecar = self.store(tmp_path, dims=Z5_DIMS)
        if outcome == 'unreadable':
            with open(pano, 'wb') as f:
                f.write(b'not a jpeg at all')
        elif outcome == 'already_clean':
            fixed_after = rp._parse_fixed_after('2025-01-01')
        elif outcome == 'dims_changed':
            record = {'pano_id': PANO, 'width': 16384, 'height': 8192}
        before = open(sidecar, 'rb').read()

        self.refuse_rewrite(monkeypatch)
        monkeypatch.setattr(os, 'remove', lambda *a, **k: pytest.fail('nothing may be deleted here'))
        if outcome == 'transient':
            def fail(*args, **kwargs):
                raise OSError('network blip')
            stub_seams(monkeypatch, fetch=fail)
        else:
            no_seams(monkeypatch)
        counts = rp.refetch_store(str(tmp_path), [record], fixed_after=fixed_after)

        assert counts['transient_failures' if outcome == 'transient' else outcome] == 1
        assert open(sidecar, 'rb').read() == before

    def test_the_copy_is_not_written_when_the_panorama_save_fails(self, tmp_path, monkeypatch, small_cap):
        """Ordering, and the only way to see it: fail the PANORAMA's save while letting the copy's succeed.

        A stub that fails every save cannot tell the two orderings apart - the copy's own write raises too,
        and _refresh_display_copy swallows it either way. Failing only the panorama makes the difference
        visible: refreshed first, the store would hold a copy of imagery that never landed, which is worse
        than the stale copy because its size makes it look freshly correct to the sweep.
        """
        pano, sidecar = self.store(tmp_path)
        before = open(sidecar, 'rb').read()
        real_save = Image.Image.save

        def only_the_panorama_fails(self, fp, *args, **kwargs):
            if str(fp).endswith(PANO + '.jpg.part'):
                raise OSError(28, 'No space left on device')
            return real_save(self, fp, *args, **kwargs)

        monkeypatch.setattr(Image.Image, 'save', only_the_panorama_fails)
        with pytest.raises(OSError):
            self.swap(tmp_path, monkeypatch)

        assert open(sidecar, 'rb').read() == before, 'the copy must not outrun the imagery it is a copy of'
        assert list((tmp_path / PANO[:2]).glob('*.part')) == []

    def test_the_recovery_measurement_still_lands_after_the_copy_is_written(self, tmp_path, monkeypatch,
                                                                           small_cap):
        """_refresh_display_copy sits between the swap and measurements.append, so a version of it that
        raised would silently drop the pilot's record for every panorama it repaired.

        Seeded WITH a copy, because that is the only case the refresh runs in now - with the switch off and
        no copy present it returns before it can raise, and the ordering would go untested.
        """
        pano, sidecar = self.store(tmp_path, dims=self.DIMS)
        Image.new('RGB', (16, 8), self.OLD).save(pano, 'JPEG')   # a real, decodable old frame

        monkeypatch.setattr(rp, 'measure_recovery', lambda old, new: {'stub': True})
        measurements = []
        stub_seams(monkeypatch)
        outcome = rp.refetch_pano(str(tmp_path), {'pano_id': PANO}, self.DIMS, rp.MAX_BLACK_FRACTION,
                                  True, measurements)

        assert outcome == 'replaced'
        assert [m['pano_id'] for m in measurements] == [PANO]
        self.assert_copy_shows(sidecar, self.NEW)

    def test_a_repaired_panorama_reads_as_current_to_the_sweep_AND_shows_the_new_imagery(
            self, tmp_path, monkeypatch, small_cap):
        """The two halves of the bug in one test. Before the fix the first assertion already passed - the
        sweep saw a copy at the cap width and skipped it - which is exactly why it needed the second."""
        pano, sidecar = self.store(tmp_path)

        assert self.swap(tmp_path, monkeypatch) == 'replaced'

        assert downscale_panos.sidecar_is_current(pano, self.DIMS, self.CAP) is True
        self.assert_copy_shows(sidecar, self.NEW)
        assert downscale_panos.downscale_store(str(tmp_path), max_width=self.CAP).written == 0


class TestRefetchRefusesAFrameLargerThanServed:
    """#181 Part 1, through refetch_store: a stored 16384x8192 file for a pano Google now serves at
    13312x6656. Before #181 frame_covers_pano passed it (nothing past a 32x16 grid has imagery), the 512-tile
    fan-out ran and the `too_black` gate refused the ~34% black stitch - LEDGERED, so the pano was never asked
    about again. Now the in-grid tile refuses it before the fan-out: three requests after the probe, the
    outcome `frame_shrank` - not ledgered, and not a failure, so it neither trips the consecutive-failure
    breaker nor fails the exit code - the stored bytes untouched, so a later pass asks again, by which time
    the stored file or Google may have changed.

    Driven through the REAL resolve_zoom_and_dims and frame_covers_pano and a real requests.Session; only the
    socket is canned. The second pano is a genuine 200 retirement - black at every tile - and must still be
    `gone`: the probe answers before the frame check, which would otherwise read those black 200s as this
    same refusal.
    """

    LARGER = 'aaLargerAAAAAAAAAAAAA'
    RETIRED = 'bbRetiredBBBBBBBBBBB'

    def test_the_frame_is_refused_unledgered_and_the_store_is_untouched(self, tmp_path, monkeypatch, capsys,
                                                                          caplog):
        larger_path = store_with_pano(tmp_path, self.LARGER, dims=(16384, 8192))
        retired_path = store_with_pano(tmp_path, self.RETIRED)
        before = {larger_path: open(larger_path, 'rb').read(), retired_path: open(retired_path, 'rb').read()}

        def answer(url):
            if self.RETIRED in url:
                return 200, BLACK_BODY
            zoom, x, y = cbk_query(url, 'zoom'), cbk_query(url, 'x'), cbk_query(url, 'y')
            served = (26, 13) if zoom == 5 else (7, 4)          # Google's 13312x6656 grid at zoom 5 and 3
            return 200, IMAGERY_BODY if x < served[0] and y < served[1] else BLACK_BODY

        adapter = canned_cbk(monkeypatch, answer)
        monkeypatch.setattr(gsv, 'fetch_pano_image', lambda *a: pytest.fail('a refused frame must not fan out'))

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': self.LARGER}, {'pano_id': self.RETIRED}])

        assert counts['frame_shrank'] == 1
        assert counts['transient_failures'] == 0
        assert counts['gone'] == 1
        assert counts['too_black'] == 0 and counts['frame_grew'] == 0 and counts['replaced'] == 0
        with open(str(tmp_path / rp.LEDGER_FILENAME), newline='') as f:
            assert list(csv.reader(f)) == [['pano_id', 'status'], [self.RETIRED, 'gone']]
        for path, data in before.items():
            assert open(path, 'rb').read() == data
        assert not os.path.exists(str(tmp_path / rp.MEASUREMENTS_FILENAME))
        larger = [(cbk_query(r.url, 'x'), cbk_query(r.url, 'y')) for r in adapter.served if self.LARGER in r.url]
        assert larger == [(0, 0), (0, 0), (32, 8), (0, 16), (31, 8)]
        retired = [r for r in adapter.served if self.RETIRED in r.url]
        assert len(retired) == 2, 'a retired pano costs the probe only - the frame check is never asked'
        out = capsys.readouterr().out
        assert 'frame disagreement' in out and self.LARGER in out
        # Both channels (CLAUDE.md): the scrape.log half is a WARNING naming the pano, exactly one of them.
        warnings = [r.getMessage() for r in caplog.records
                    if r.levelno == logging.WARNING and 'frame disagreement' in r.getMessage()]
        assert len(warnings) == 1 and self.LARGER in warnings[0]

    def test_six_in_a_row_do_not_trip_the_consecutive_failure_breaker(self, tmp_path, monkeypatch):
        """Review finding 1: as a raise, five of these stopped the pass (`consecutive-failures`) and the sixth
        was never asked - every pass, for ever, since nothing is ledgered. A work-list made of them (#213's
        black-band list) is the realistic case. One more than the breaker's limit, all asked, none ledgered."""
        count = rp.MAX_CONSECUTIVE_FAILURES + 1
        ids = [('%02dLarger' % i).ljust(20, 'A') for i in range(count)]
        for pano_id in ids:
            store_with_pano(tmp_path, pano_id, dims=(16384, 8192))

        def answer(url):
            zoom, x, y = cbk_query(url, 'zoom'), cbk_query(url, 'x'), cbk_query(url, 'y')
            served = (26, 13) if zoom == 5 else (7, 4)
            return 200, IMAGERY_BODY if x < served[0] and y < served[1] else BLACK_BODY

        adapter = canned_cbk(monkeypatch, answer)
        monkeypatch.setattr(gsv, 'fetch_pano_image', lambda *a: pytest.fail('a refused frame must not fan out'))

        counts = rp.refetch_store(str(tmp_path), [{'pano_id': pano_id} for pano_id in ids])

        assert counts['frame_shrank'] == count
        assert 'stop_reason' not in counts and counts['transient_failures'] == 0
        assert len(adapter.served) == 5 * count
        with open(str(tmp_path / rp.LEDGER_FILENAME), newline='') as f:
            assert list(csv.reader(f)) == [['pano_id', 'status']]


class TestARefusedProbeIsTransient:
    """#166 option (b), composed: the two probes now raise on any status but 200, and refetch_store must
    count that as a transient failure - unledgered, file untouched, pass carrying on - rather than as `gone`
    (a probe refused at resolve) or as a frame that covers (a probe refused at the edge, which used to let
    the fan-out run on a grid nothing confirmed).

    Driven through the REAL resolve_zoom_and_dims and frame_covers_pano and a real requests.Session; only
    the socket is canned (test_gsv_stitcher.canned_cbk). The first pano in each test is refused, the second
    is a genuine 200 retirement, so the same pass shows both the transient and the permanent path.
    """

    REFUSED = 'aaRefusedAAAAAAAAAAA'
    RETIRED = 'bbRetiredBBBBBBBBBBB'

    def ledger_rows(self, tmp_path):
        with open(str(tmp_path / rp.LEDGER_FILENAME), newline='') as f:
            return list(csv.reader(f))

    def run(self, tmp_path, monkeypatch, answer):
        refused_path = store_with_pano(tmp_path, self.REFUSED)
        store_with_pano(tmp_path, self.RETIRED)
        before = open(refused_path, 'rb').read()
        canned_cbk(monkeypatch, answer)

        fetched = []

        def recording_fetch(pano_id, width, height, zoom):
            fetched.append(pano_id)
            return gsv.StitchedPano(Image.new('RGB', (width, height), (10, 200, 10)), 0, False)

        monkeypatch.setattr(gsv, 'fetch_pano_image', recording_fetch)
        counts = rp.refetch_store(str(tmp_path), [{'pano_id': self.REFUSED}, {'pano_id': self.RETIRED}])
        return counts, fetched, before, open(refused_path, 'rb').read()

    def test_a_refused_zoom_probe_is_not_gone(self, tmp_path, monkeypatch):
        def answer(url):
            return (403 if self.REFUSED in url else 200), BLACK_BODY

        counts, fetched, before, after = self.run(tmp_path, monkeypatch, answer)

        assert counts['transient_failures'] == 1
        assert counts['gone'] == 1                        # the 200 retirement, still permanent
        assert self.ledger_rows(tmp_path) == [['pano_id', 'status'], [self.RETIRED, 'gone']]
        assert fetched == []
        assert after == before

    def test_a_refused_frame_probe_does_not_pass_the_frame(self, tmp_path, monkeypatch):
        """The acceptance-direction hole. Before #166 (b) the 403 black edges read as "covers", the fan-out
        ran, and the stored panorama was replaced on a grid nothing had confirmed."""
        def answer(url):
            if self.RETIRED in url:
                return 200, BLACK_BODY
            if (cbk_query(url, 'x'), cbk_query(url, 'y')) == (0, 0):
                return 200, IMAGERY_BODY                  # the zoom probe: imagery, so zoom 5
            return 403, BLACK_BODY                        # the frame probe's edge tiles

        counts, fetched, before, after = self.run(tmp_path, monkeypatch, answer)

        assert counts['transient_failures'] == 1
        assert counts['replaced'] == 0
        assert counts['gone'] == 1
        assert self.ledger_rows(tmp_path) == [['pano_id', 'status'], [self.RETIRED, 'gone']]
        assert fetched == []
        assert after == before


# --- --recover-truncated (#274) ---------------------------------------------------------------------------
#
# A stored 13312x6656 file of a pano recorded (and served) at 16384x8192 is the top-left 26x13 tiles of the
# 32x16 grid. The mode fetches at the RECORDED frame and swaps only when the fresh stitch's top-left
# 13312x6656 matches the stored file over the horizon band - recompressed against recompressed - so a swap
# never deletes a picture Google has since re-rendered.
#
# The gate decodes pixels, so the forged-SOF fixture cannot reach it. Everything past the zero-request
# decisions runs at a scaled geometry (the same 26x13-in-32x16 tile shape at 32-px tiles, every edge
# MCU-aligned) with real, decodable JPEGs of seeded noise; one test runs the shipped geometry end to end.

SMALL_STORED = (832, 416)        # 26 x 13 tiles of 32 px
SMALL_RECORDED = (1024, 512)     # 32 x 16 tiles
SMALL_TILE = 32
SMALL_BAND = (160, 352)          # tile rows 5-10, the scaled BAND_ROWS[8192]
SMALL_STORED_BAND = (128, 288)   # tile rows 4-8, the scaled BAND_ROWS[6656]: the WRONG band to read
REAL_STORED, REAL_RECORDED = (13312, 6656), (16384, 8192)


@pytest.fixture
def small_truncation(monkeypatch):
    """The mode's geometry, scaled down: one table row, as the shipped one is."""
    monkeypatch.setattr(rp, 'TRUNCATED_FRAMES', {
        (SMALL_STORED, SMALL_RECORDED): rp.TruncationGeometry(tile=SMALL_TILE, band_rows=SMALL_BAND)})


def noise(seed=274, dims=SMALL_RECORDED):
    """Seeded RGB noise: the worst case for a JPEG round trip, which is what pins the recompression."""
    rng = np.random.default_rng(seed)
    return Image.fromarray(rng.integers(0, 256, size=(dims[1], dims[0], 3), dtype=np.uint8), 'RGB')


def store_truncated(tmp_path, truth, pano_id=PANO, mtime='2026-01-01', stored=SMALL_STORED):
    """The stored file: the top-left `stored` corner of `truth`, saved as the old stitcher saved it."""
    shard = tmp_path / pano_id[:2]
    shard.mkdir(parents=True, exist_ok=True)
    path = shard / (pano_id + '.jpg')
    truth.crop((0, 0) + stored).save(str(path), 'jpeg')
    stamp = rp._parse_fixed_after(mtime)
    os.utime(str(path), (stamp, stamp))
    return str(path)


def recorded(pano_id=PANO, dims=SMALL_RECORDED):
    return {'pano_id': pano_id, 'width': dims[0], 'height': dims[1]}


def serve(monkeypatch, fresh, **kwargs):
    """Stub the seams so the fan-out returns `fresh` (a copy per call)."""
    return stub_seams(monkeypatch, fetch=lambda p, w, h, z: gsv.StitchedPano(fresh.copy(), 0, False),
                      **kwargs)


def recover(tmp_path, records, **kwargs):
    return rp.refetch_store(str(tmp_path), records, recover_truncated=True, **kwargs)


def ledger_rows(tmp_path):
    with open(str(tmp_path / rp.LEDGER_FILENAME), newline='') as f:
        return list(csv.reader(f))


class TestRecoverTruncatedConstants:
    def test_the_new_outcomes_are_registered(self):
        assert {'not_truncated', 'recovered', 'mismatch'} <= set(rp.OUTCOMES)
        assert {'recovered', 'mismatch'} <= set(rp.LEDGERED_OUTCOMES)
        assert {'recovered', 'mismatch'} <= set(rp.FAN_OUT_OUTCOMES)
        assert 'not_truncated' not in rp.LEDGERED_OUTCOMES
        assert rp.RECOVER_REOPENS == ('frame_grew',)

    def test_the_shipped_table_is_the_exact_pair_and_its_band_is_the_recorded_heights(self):
        """D1: the exact pair only. The band comes from the RECORDED height - the tiles are the true pano's -
        so it is BAND_ROWS[8192] (2560-5632), not BAND_ROWS[6656]."""
        assert set(rp.TRUNCATED_FRAMES) == {(REAL_STORED, REAL_RECORDED)}
        geometry = rp.TRUNCATED_FRAMES[(REAL_STORED, REAL_RECORDED)]
        assert geometry.tile == gsv_tiles.TILE_SIZE == 512
        assert tuple(geometry.band_rows) == rp.band_pixel_rows(8192)[1] == (2560, 5632)

    def test_the_band_threshold_separates_the_committed_rerender_populations(self):
        """MATCH_MAX_BAND_MAE is the geometric midpoint of the two populations in
        reports/data/2026-09-06-rerender-probe.json (same <= 0.0742, re-rendered >= 3.3823, saved against
        saved). It must lie strictly between them."""
        with open(os.path.join(REPO_ROOT, 'reports', 'data', '2026-09-06-rerender-probe.json'),
                  encoding='utf8') as f:
            records = json.load(f)['records']
        same = max(r['horizon']['mae'] for r in records if not r['rerendered'])
        rerendered = min(r['horizon']['mae'] for r in records if r['rerendered'])
        assert same < rp.MATCH_MAX_BAND_MAE < rerendered
        assert rp.MATCH_MAX_BAND_MAE == pytest.approx((same * rerendered) ** 0.5, abs=0.01)
        assert rp.MATCH_MAX_TILE_MAE == 1.5


class TestMatchTruncated:
    """The gate as a pure function: stored luma in, fresh raster in, numbers and a verdict out."""

    def stored_luma(self, truth):
        buf = io.BytesIO()
        truth.crop((0, 0) + SMALL_STORED).save(buf, 'jpeg')
        buf.seek(0)
        return rp._luma_of_file(buf)

    def test_the_same_picture_matches_at_zero_recompressed_and_well_above_threshold_raw(self):
        """Recompression is the point: stored-against-raw reads well above 0.5 on the same picture, so a
        gate that skipped the re-encode would refuse every truncated file."""
        truth = noise()
        result = rp.match_truncated(self.stored_luma(truth), truth, SMALL_BAND, SMALL_TILE, detail=True)

        assert result['match'] is True
        assert result['band_mae'] < 0.01
        assert result['worst_tile_mae'] < 0.01
        assert result['band_mae_raw'] > rp.MATCH_MAX_BAND_MAE

    def test_a_different_picture_is_a_mismatch(self):
        result = rp.match_truncated(self.stored_luma(noise(1)), noise(2), SMALL_BAND, SMALL_TILE)

        assert result['match'] is False
        assert result['band_mae'] > rp.MATCH_MAX_BAND_MAE

    def test_the_raw_figures_are_computed_only_for_the_record(self):
        """#275 review S1: band_mae_raw and tile_frac_over_8 each cost a raster, and only --measure reads them."""
        truth = noise()
        result = rp.match_truncated(self.stored_luma(truth), truth, SMALL_BAND, SMALL_TILE)

        assert set(result) == {'match', 'band_mae', 'worst_tile_mae'}

    @pytest.mark.parametrize('detail, diffs_per_strip', [(False, 1), (True, 2)])
    def test_the_raw_diff_is_skipped_unless_asked(self, monkeypatch, detail, diffs_per_strip):
        """#275 review 2: the key check above passes with the loop's `if detail:` removed, since the result
        keys are added by a second branch. Counting _abs_diff calls kills that mutant."""
        truth = noise()
        stored = self.stored_luma(truth)
        calls = []
        real = rp._abs_diff
        monkeypatch.setattr(rp, '_abs_diff', lambda a, b: calls.append(1) or real(a, b))

        rp.match_truncated(stored, truth, SMALL_BAND, SMALL_TILE, detail=detail)

        assert len(calls) == diffs_per_strip * (SMALL_BAND[1] - SMALL_BAND[0]) // SMALL_TILE

    @pytest.mark.parametrize('band, tile', [
        ((160, 360), SMALL_TILE),     # the band's height: 200 rows, so 8 would be dropped silently
        (SMALL_BAND, 48),             # the stored width: 832 is not a multiple of 48
    ])
    def test_a_tile_that_does_not_divide_the_band_is_refused(self, band, tile):
        """A partial strip would silently leave the tile check (second review, finding 3)."""
        truth = noise()
        with pytest.raises(ValueError, match='does not divide'):
            rp.match_truncated(self.stored_luma(truth), truth, band, tile)

    @pytest.mark.parametrize('band, tile', [
        (SMALL_BAND, 0),                                # tile 0 would be a ZeroDivisionError
        (SMALL_BAND, -32),
        ((SMALL_STORED[1] - 64, SMALL_STORED[1] + 32), SMALL_TILE),   # runs past the stored file
        ((-32, 64), SMALL_TILE),
        ((SMALL_BAND[0], SMALL_BAND[0]), SMALL_TILE),   # empty
    ])
    def test_a_band_or_tile_that_does_not_fit_the_file_is_refused(self, band, tile):
        """#275 review 2: before, a band past the file's last row made numpy return a short strip, and the
        error was a reshape's, not one naming the band."""
        truth = noise()
        with pytest.raises(ValueError, match='do not fit'):
            rp.match_truncated(self.stored_luma(truth), truth, band, tile)

    def test_every_table_row_divides_into_whole_tiles(self):
        for (stored, _recorded), geometry in rp.TRUNCATED_FRAMES.items():
            top, bottom = geometry.band_rows
            assert geometry.tile > 0
            assert stored[0] % geometry.tile == 0 and (bottom - top) % geometry.tile == 0
            assert 0 <= top < bottom <= stored[1]
            # Strip edges on 16-px MCU boundaries (4:2:0 is 16x16), so each strip encodes alone as it does
            # inside the whole band; that is what the strip-at-a-time gate rests on (#275 review 2).
            assert geometry.tile % 16 == 0 and top % 16 == 0

    def test_it_reports_a_per_tile_grid_over_the_band(self):
        truth = noise()
        result = rp.match_truncated(self.stored_luma(truth), truth, SMALL_BAND, SMALL_TILE, detail=True)

        grid = result['tile_frac_over_8']
        assert len(grid) == (SMALL_BAND[1] - SMALL_BAND[0]) // SMALL_TILE == 6
        assert all(len(row) == SMALL_STORED[0] // SMALL_TILE == 26 for row in grid)


class TestRecoverTruncatedDecisions:
    """The zero-request half: which rows the mode will fetch, and at what frame."""

    def decide(self, tmp_path, record, recover_truncated=True, allow_dims_change=False, fixed_after='2026-08-07'):
        return rp.decide_without_fetching(str(tmp_path), record, rp._parse_fixed_after(fixed_after),
                                          allow_dims_change, recover_truncated=recover_truncated)

    def test_the_pair_is_fetched_at_the_recorded_frame(self, tmp_path):
        store_with_pano(tmp_path, dims=REAL_STORED)

        assert self.decide(tmp_path, recorded(dims=REAL_RECORDED)) == (None, REAL_RECORDED)

    @pytest.mark.parametrize('stored, listed', [
        (REAL_RECORDED, REAL_RECORDED),     # already at the recorded frame
        (REAL_STORED, None),                # no recorded frame in the work-list
        (REAL_STORED, (14336, 7168)),       # another pair
        ((8192, 4096), REAL_RECORDED),      # a sub-grid the table does not hold (D1)
    ])
    def test_anything_but_the_pair_is_not_truncated_at_zero_requests(self, tmp_path, monkeypatch, stored,
                                                                     listed):
        no_seams(monkeypatch)
        store_with_pano(tmp_path, dims=stored)
        record = {'pano_id': PANO} if listed is None else recorded(dims=listed)

        assert self.decide(tmp_path, record) == ('not_truncated', None)
        counts = recover(tmp_path, [record])
        assert counts['not_truncated'] == 1
        assert rp.load_ledger(str(tmp_path / rp.LEDGER_FILENAME)) == set()

    def test_absent_is_still_absent(self, tmp_path):
        assert self.decide(tmp_path, recorded(dims=REAL_RECORDED)) == ('absent', None)

    def test_the_pair_beside_a_kept_original_is_never_fetched(self, tmp_path, monkeypatch, capsys):
        """#185 Part 2: a 13312x6656 copy resampled from a 16384x8192 `.native` has exactly the truncated pair's
        frames once the app's record is corrected, and it is the whole pano, not a corner. Unrefused it would spend a
        full fan-out to end as `mismatch`, ledgered for good. Neither mode calls it a truncated file."""
        no_seams(monkeypatch)
        path = store_with_pano(tmp_path, dims=REAL_STORED)
        native = TestDecideWithoutFetching.keep_original_beside(path)
        before = (open(path, 'rb').read(), open(native, 'rb').read())

        counts = recover(tmp_path, [recorded(dims=REAL_RECORDED)])
        assert counts['kept_original'] == 1
        assert self.decide(tmp_path, recorded(dims=REAL_RECORDED), recover_truncated=False,
                           allow_dims_change=True) == ('kept_original', None)
        assert 'is a truncated file' not in capsys.readouterr().out
        assert rp.load_ledger(str(tmp_path / rp.LEDGER_FILENAME)) == set()
        assert (open(path, 'rb').read(), open(native, 'rb').read()) == before

    def test_a_kept_original_does_not_change_the_cheaper_answers(self, tmp_path, monkeypatch):
        no_seams(monkeypatch)
        TestDecideWithoutFetching.keep_original_beside(store_with_pano(tmp_path, dims=REAL_STORED))
        assert self.decide(tmp_path, recorded(dims=(14336, 7168))) == ('not_truncated', None)

    def test_a_cut_short_file_of_the_right_dims_is_unreadable_and_never_reaches_the_breaker(self, tmp_path,
                                                                                           monkeypatch):
        """Its header still says 13312x6656, so only the whole-file check sees it. Zero requests, and one
        more than the breaker's limit of them must all be decided."""
        no_seams(monkeypatch)
        ids = ['p%02d%s' % (i, 'X' * 17) for i in range(rp.MAX_CONSECUTIVE_FAILURES + 1)]
        for pano_id in ids:
            path = store_with_pano(tmp_path, pano_id, dims=REAL_STORED)
            data = open(path, 'rb').read()
            with open(path, 'wb') as f:
                f.write(data[:len(data) // 2])
        assert self.decide(tmp_path, recorded(ids[0], REAL_RECORDED)) == ('unreadable', None)

        counts = recover(tmp_path, [recorded(p, REAL_RECORDED) for p in ids])

        assert counts['unreadable'] == len(ids)
        assert 'stop_reason' not in counts and not counts['transient_failures']

    def test_the_fixed_after_gate_does_not_apply(self, tmp_path):
        """A truncated file written after 2026-08-07 is still truncated; `already_clean` would skip it."""
        store_with_pano(tmp_path, dims=REAL_STORED, mtime='2026-12-01')

        assert self.decide(tmp_path, recorded(dims=REAL_RECORDED)) == (None, REAL_RECORDED)

    def test_allow_dims_change_no_longer_swaps_the_pair_ungated(self, tmp_path, caplog, capsys):
        """Without the mode, --allow-dims-change used to fetch the pair at 16384x8192 and swap it with no
        match gate. Now the pair stays dims_changed, with a pointer to the mode on both channels."""
        store_with_pano(tmp_path, dims=REAL_STORED)

        with caplog.at_level(logging.WARNING):
            assert self.decide(tmp_path, recorded(dims=REAL_RECORDED), recover_truncated=False,
                               allow_dims_change=True) == ('dims_changed', None)

        assert '--recover-truncated' in capsys.readouterr().out
        assert '--recover-truncated' in caplog.text

    def test_allow_dims_change_on_a_non_pair_behaves_as_before(self, tmp_path):
        store_with_pano(tmp_path, dims=REAL_RECORDED)

        assert self.decide(tmp_path, recorded(dims=REAL_STORED), recover_truncated=False,
                           allow_dims_change=True) == (None, REAL_STORED)


class TestRecoverTruncatedSwap:
    def test_a_matching_fetch_is_recovered_at_the_recorded_frame(self, tmp_path, monkeypatch, small_truncation):
        truth = noise()
        path = store_truncated(tmp_path, truth)
        fetched = serve(monkeypatch, truth)

        counts = recover(tmp_path, [recorded()])

        assert counts['recovered'] == 1
        assert fetched == [(PANO, SMALL_RECORDED[0], SMALL_RECORDED[1], 5)]
        with Image.open(path) as im:
            assert im.size == SMALL_RECORDED
        assert ledger_rows(tmp_path) == [['pano_id', 'status'], [PANO, 'recovered']]
        assert list((tmp_path / PANO[:2]).glob('*.part')) == []

    def test_a_different_picture_is_a_mismatch_and_the_stored_file_survives(self, tmp_path, monkeypatch,
                                                                            small_truncation, caplog, capsys):
        path = store_truncated(tmp_path, noise(1))
        before = open(path, 'rb').read()
        serve(monkeypatch, noise(2))

        with caplog.at_level(logging.WARNING):
            counts = recover(tmp_path, [recorded()])

        assert counts['mismatch'] == 1 and not counts['recovered']
        assert open(path, 'rb').read() == before
        assert ledger_rows(tmp_path) == [['pano_id', 'status'], [PANO, 'mismatch']]
        (line,) = [r.getMessage() for r in caplog.records if 'mismatch' in r.getMessage() and PANO in r.getMessage()]
        assert 'band MAE' in line and 'worst tile MAE' in line
        assert PANO in capsys.readouterr().out

    def test_a_difference_only_in_the_stored_heights_band_rows_is_still_recovered(self, tmp_path, monkeypatch,
                                                                                  small_truncation):
        """Pins the band SOURCE: rows 128-160 are inside the scaled BAND_ROWS[6656] but above the scaled
        BAND_ROWS[8192]. A gate that read the stored height's band would see this and refuse."""
        truth = noise()
        store_truncated(tmp_path, truth)
        fresh = truth.copy()
        fresh.paste(noise(9, (SMALL_STORED[0], SMALL_BAND[0] - SMALL_STORED_BAND[0])), (0, SMALL_STORED_BAND[0]))
        serve(monkeypatch, fresh)

        assert recover(tmp_path, [recorded()])['recovered'] == 1

    # #275 review 2: the first and last tile rows and the last column are where the strip loop's bounds
    # live; range(rows - 1) and range(1, rows) each pass every interior position.
    @pytest.mark.parametrize('column, row', [(3, 2), (0, 0), (SMALL_STORED[0] // SMALL_TILE - 1,
                                                          (SMALL_BAND[1] - SMALL_BAND[0]) // SMALL_TILE - 1)],
                             ids=['interior', 'first-row', 'last-row-last-column'])
    def test_one_changed_tile_is_a_mismatch_even_when_the_band_mean_passes(self, tmp_path, monkeypatch,
                                                                         small_truncation, column, row):
        truth = noise()
        path = store_truncated(tmp_path, truth)
        before = open(path, 'rb').read()
        fresh = truth.copy()
        fresh.paste(noise(9, (SMALL_TILE, SMALL_TILE)), (SMALL_TILE * column, SMALL_BAND[0] + SMALL_TILE * row))
        serve(monkeypatch, fresh)
        measurements = []

        outcome = rp.refetch_pano(str(tmp_path), recorded(), SMALL_RECORDED, rp.MAX_BLACK_FRACTION, True,
                                  measurements, recover_truncated=True)

        assert outcome == 'mismatch'
        assert open(path, 'rb').read() == before
        (record,) = measurements
        assert record['band_mae'] < rp.MATCH_MAX_BAND_MAE < rp.MATCH_MAX_TILE_MAE < record['worst_tile_mae']

    def test_a_one_level_shift_fails_the_band_check_alone(self, tmp_path, monkeypatch, small_truncation):
        """#275 review S3: the band threshold as a gate. +1 on every channel moves luma by one level,
        on the first 24 of every 32 rows, so the band reads 0.83 and the worst tile 1.25 - under
        MATCH_MAX_TILE_MAE - and only the band check (0.5) refuses it. Kills `'match': worst_tile <= max_tile_mae`."""
        truth = noise()
        path = store_truncated(tmp_path, truth)
        before = open(path, 'rb').read()
        pixels = np.asarray(truth, dtype=np.int16).copy()
        for y in range(0, pixels.shape[0], 32):
            pixels[y:y + 24] += 1
        shifted = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8))
        serve(monkeypatch, shifted)
        measurements = []

        outcome = rp.refetch_pano(str(tmp_path), recorded(), SMALL_RECORDED, rp.MAX_BLACK_FRACTION, True,
                                  measurements, recover_truncated=True)

        assert outcome == 'mismatch'
        assert open(path, 'rb').read() == before
        (record,) = measurements
        assert rp.MATCH_MAX_BAND_MAE < record['band_mae'] < rp.MATCH_MAX_TILE_MAE
        assert record['worst_tile_mae'] <= rp.MATCH_MAX_TILE_MAE

    def test_a_stored_file_that_will_not_decode_is_unreadable_before_any_request(self, tmp_path, monkeypatch,
                                                                                 small_truncation):
        """Header and end marker whole, so stored_jpeg_verdict's cheap check passes it; but its scan names a
        component the frame does not have, so libjpeg refuses the body. Before the #275 review this failed only
        after the fan-out, on every run. (A forged-SOF file is no use here: libjpeg pads a premature end with
        grey and decodes it.)"""
        path = store_truncated(tmp_path, noise())
        data = bytearray(open(path, 'rb').read())
        data[data.index(b'\xff\xda') + 5] = 9          # SOS component selector: no component 9 exists
        open(path, 'wb').write(bytes(data))
        assert common.stored_jpeg_verdict(path) == common.STORED_JPEG_COMPLETE
        no_seams(monkeypatch)

        counts = recover(tmp_path, [recorded()])

        assert counts['unreadable'] == 1 and not counts['transient_failures']

    @pytest.mark.parametrize('error', [PermissionError(errno.EACCES, 'denied'), OSError(errno.EIO, 'I/O error'),
                                       FileNotFoundError(errno.ENOENT, 'gone')])
    def test_an_os_error_reading_the_stored_file_is_transient_not_unreadable(self, tmp_path, monkeypatch,
                                                                             small_truncation, error):
        """#275 review 2: `unreadable` is a statement about the file's bytes. An OS error (a flaky mount, a
        permission) says nothing about them, so it is a transient failure, retried next run."""
        store_truncated(tmp_path, noise())
        no_seams(monkeypatch)

        def fail(fp):
            raise error
        monkeypatch.setattr(rp, '_luma_of_file', fail)

        counts = recover(tmp_path, [recorded()])

        assert counts['transient_failures'] == 1 and not counts['unreadable']
        assert ledger_rows(tmp_path)[1:] == []

    @pytest.mark.parametrize('outcome_if_unchanged, fresh_seed', [('recovered', None), ('mismatch', 9)])
    def test_a_stored_file_that_changes_during_the_fetch_is_neither_judged_nor_swapped(
            self, tmp_path, monkeypatch, small_truncation, outcome_if_unchanged, fresh_seed):
        """#275 review 2: the luma is decoded before the fetch; a file rewritten while the fan-out ran (another
        writer, a restore) must not be judged on that stale decode, nor overwritten. Transient, unledgered."""
        truth = noise()
        path = store_truncated(tmp_path, truth)
        fresh = truth if fresh_seed is None else noise(fresh_seed, SMALL_RECORDED)

        def fetch_while_someone_writes(pano_id, w, h, z):
            stat = os.stat(path)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10 ** 9))
            return gsv.StitchedPano(fresh.copy(), 0, False)
        stub_seams(monkeypatch, fetch=fetch_while_someone_writes)
        changed = open(path, 'rb').read()

        counts = recover(tmp_path, [recorded()])

        assert counts['transient_failures'] == 1 and not counts[outcome_if_unchanged]
        assert open(path, 'rb').read() == changed
        assert ledger_rows(tmp_path)[1:] == []

    def test_a_stored_file_that_changes_while_the_gate_runs_is_not_swapped(self, tmp_path, monkeypatch,
                                                                         small_truncation):
        """The second check, just before the swap: the gate takes seconds at the shipped size. Kills its
        removal, which the test above cannot see (the first check fires there)."""
        truth = noise()
        path = store_truncated(tmp_path, truth)
        serve(monkeypatch, truth)
        real = rp.match_truncated

        def match_while_someone_writes(*args, **kwargs):
            stat = os.stat(path)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10 ** 9))
            return real(*args, **kwargs)
        monkeypatch.setattr(rp, 'match_truncated', match_while_someone_writes)
        before = open(path, 'rb').read()

        counts = recover(tmp_path, [recorded()])

        assert counts['transient_failures'] == 1 and not counts['recovered']
        assert open(path, 'rb').read() == before
        assert ledger_rows(tmp_path)[1:] == []

    def test_the_gate_runs_before_any_write(self, tmp_path, monkeypatch, small_truncation):
        store_truncated(tmp_path, noise(1))
        serve(monkeypatch, noise(2))
        monkeypatch.setattr(rp, 'atomic_output_path', lambda *a, **k: pytest.fail('wrote before the gate'))
        monkeypatch.setattr(rp, 'write_downscaled_sidecar', lambda *a, **k: pytest.fail('copy before the gate'))

        assert rp.refetch_pano(str(tmp_path), recorded(), SMALL_RECORDED, rp.MAX_BLACK_FRACTION, False, [],
                               recover_truncated=True) == 'mismatch'

    @pytest.mark.parametrize('outcome, seams', [
        ('gone', dict(resolve=lambda info: None)),
        ('frame_grew', dict(covers=False)),
        ('frame_shrank', dict(covers=SHRANK)),
        ('upscaled', dict(fetch=lambda p, w, h, z: gsv.StitchedPano(noise(3, (w, h)), 0, True))),
        ('undersized', dict(fetch=lambda p, w, h, z: gsv.StitchedPano(noise(3, (w, h)), 7, False))),
        ('too_black', dict(fetch=lambda p, w, h, z: gsv.StitchedPano(Image.new('RGB', (w, h)), 0, False))),
        # The mode's own refusal (#275 review S2): a copy rewritten from a re-rendered stitch beside the kept
        # pano would read as current for ever.
        ('mismatch', dict(fetch=lambda p, w, h, z: gsv.StitchedPano(noise(2, (w, h)), 0, False))),
    ])
    def test_every_older_refusal_still_leaves_the_file_and_its_copy_alone(self, tmp_path, monkeypatch,
                                                                          small_truncation, outcome, seams):
        monkeypatch.setattr(common, 'DOWNSCALED_MAX_WIDTH', 512)
        path = store_truncated(tmp_path, noise())
        sidecar = common.downscaled_sidecar_path(path)
        Image.new('RGB', (512, 256), (200, 20, 20)).save(sidecar, 'JPEG')
        before, copy_before = open(path, 'rb').read(), open(sidecar, 'rb').read()
        stub_seams(monkeypatch, **seams)

        counts = recover(tmp_path, [recorded()])

        assert counts[outcome] == 1
        assert open(path, 'rb').read() == before
        assert open(sidecar, 'rb').read() == copy_before
        assert ([PANO, outcome] in ledger_rows(tmp_path)) == (outcome in rp.LEDGERED_OUTCOMES)

    def test_mismatch_and_recovered_exit_zero(self, tmp_path, monkeypatch, small_truncation, capsys):
        store_truncated(tmp_path, noise(1), 'aaBBccDDeeFFggHHiiJJ')
        store_truncated(tmp_path, noise(5), 'zzYYxxWWvvUUttSSrrQQ')
        stub_seams(monkeypatch, fetch=lambda p, w, h, z: gsv.StitchedPano(noise(5 if p.startswith('zz') else 2),
                                                                          0, False))
        worklist = tmp_path / 'w.csv'
        worklist.write_text('pano_id,width,height\naaBBccDDeeFFggHHiiJJ,1024,512\nzzYYxxWWvvUUttSSrrQQ,1024,512\n')

        assert rp.main([str(tmp_path), '--worklist', str(worklist), '--recover-truncated']) == 0

        out = capsys.readouterr().out
        assert 'mismatch' in out and 'recovered' in out


class TestRecoverTruncatedLedger:
    def seed_ledger(self, tmp_path, *statuses):
        (tmp_path / rp.LEDGER_FILENAME).write_text(
            'pano_id,status\n' + ''.join('%s,%s\n' % (PANO, s) for s in statuses))

    def test_a_prior_frame_grew_does_not_block_the_mode(self, tmp_path, monkeypatch, small_truncation):
        truth = noise()
        store_truncated(tmp_path, truth)
        self.seed_ledger(tmp_path, 'frame_grew')
        fetched = serve(monkeypatch, truth)

        counts = recover(tmp_path, [recorded()])

        assert counts['recovered'] == 1 and len(fetched) == 1
        assert not counts['skipped_ledgered']

    @pytest.mark.parametrize('status', ['gone', 'replaced', 'recovered', 'mismatch', 'upscaled', 'too_black'])
    def test_every_other_ledgered_status_blocks_the_mode_at_zero_requests(self, tmp_path, monkeypatch,
                                                                          small_truncation, status):
        store_truncated(tmp_path, noise())
        self.seed_ledger(tmp_path, 'frame_grew', status)
        no_seams(monkeypatch)

        assert recover(tmp_path, [recorded()])['skipped_ledgered'] == 1

    def test_without_the_flag_a_frame_grew_row_still_blocks(self, tmp_path, monkeypatch):
        store_with_pano(tmp_path)
        self.seed_ledger(tmp_path, 'frame_grew')
        no_seams(monkeypatch)

        assert rp.refetch_store(str(tmp_path), [{'pano_id': PANO}])['skipped_ledgered'] == 1

    def test_a_second_frame_grew_in_the_mode_does_not_grow_the_ledger(self, tmp_path, monkeypatch,
                                                                     small_truncation):
        store_truncated(tmp_path, noise())
        self.seed_ledger(tmp_path, 'frame_grew')
        stub_seams(monkeypatch, covers=False)

        assert recover(tmp_path, [recorded()])['frame_grew'] == 1
        assert ledger_rows(tmp_path).count([PANO, 'frame_grew']) == 1

    def test_load_ledger_statuses_keeps_every_status_per_id(self, tmp_path):
        self.seed_ledger(tmp_path, 'frame_grew', 'gone', 'teleported')

        assert rp.load_ledger_statuses(str(tmp_path / rp.LEDGER_FILENAME)) == {PANO: {'frame_grew', 'gone'}}


class TestRecoverTruncatedDisplayCopy:
    CAP = 512

    @pytest.fixture
    def small_cap(self, monkeypatch):
        monkeypatch.setattr(common, 'DOWNSCALED_MAX_WIDTH', self.CAP)

    def seeded(self, tmp_path, truth, with_copy=True):
        path = store_truncated(tmp_path, truth)
        sidecar = common.downscaled_sidecar_path(path)
        if with_copy:
            # Cut from the truncated file: the SAME dims a copy of the recovered file has (downscaled_size
            # gives 512x256 for both 832x416 and 1024x512), so only its pixels can tell it is stale.
            with Image.open(path) as old:
                old.resize((self.CAP, self.CAP // 2), Image.BOX).save(sidecar, 'JPEG')
        return path, sidecar

    def test_an_existing_copy_is_rewritten_from_the_recovered_raster(self, tmp_path, monkeypatch, small_cap,
                                                                     small_truncation):
        truth = noise()
        path, sidecar = self.seeded(tmp_path, truth)
        stale = np.asarray(Image.open(sidecar).convert('L'), dtype=np.float32)
        serve(monkeypatch, truth)

        assert recover(tmp_path, [recorded()])['recovered'] == 1

        expected = np.asarray(truth.resize((self.CAP, self.CAP // 2), Image.BOX).convert('L'), dtype=np.float32)
        with Image.open(sidecar) as copy:
            assert copy.size == (self.CAP, self.CAP // 2)
            fresh = np.asarray(copy.convert('L'), dtype=np.float32)
        assert abs(fresh - expected).mean() < abs(stale - expected).mean() / 2

    def test_no_copy_is_created_where_there_was_none(self, tmp_path, monkeypatch, small_cap, small_truncation):
        truth = noise()
        path, sidecar = self.seeded(tmp_path, truth, with_copy=False)
        serve(monkeypatch, truth)

        assert recover(tmp_path, [recorded()])['recovered'] == 1
        assert not os.path.exists(sidecar)

    def test_a_failed_rewrite_deletes_the_copy_and_the_swap_stands(self, tmp_path, monkeypatch, small_cap,
                                                                   small_truncation):
        truth = noise()
        path, sidecar = self.seeded(tmp_path, truth)
        serve(monkeypatch, truth)

        def refuse(*args, **kwargs):
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(rp, 'write_downscaled_sidecar', refuse)

        assert recover(tmp_path, [recorded()])['recovered'] == 1
        assert not os.path.exists(sidecar)
        with Image.open(path) as im:
            assert im.size == SMALL_RECORDED


class TestRecoverTruncatedMeasure:
    KEYS = {'mode', 'outcome', 'pano_id', 'band_mae', 'band_mae_raw', 'worst_tile_mae', 'tile_frac_over_8',
            'below_band_mae', 'max_band_mae', 'max_tile_mae', 'stored_dims', 'recorded_dims', 'old_bytes',
            'stored_mtime'}

    def records(self, tmp_path):
        return [json.loads(line) for line in
                (tmp_path / rp.TRUNCATED_MEASUREMENTS_FILENAME).read_text().splitlines()]

    @pytest.mark.parametrize('outcome', ['recovered', 'mismatch'])
    def test_both_outcomes_write_a_record(self, tmp_path, monkeypatch, small_truncation, outcome):
        truth = noise(1)
        path = store_truncated(tmp_path, truth)
        old_bytes = os.path.getsize(path)
        serve(monkeypatch, truth if outcome == 'recovered' else noise(2))

        assert recover(tmp_path, [recorded()], measure=True)[outcome] == 1

        (record,) = self.records(tmp_path)
        assert self.KEYS <= set(record)
        assert record['outcome'] == outcome and record['mode'] == 'recover_truncated'
        assert record['pano_id'] == PANO and record['old_bytes'] == old_bytes
        assert record['stored_dims'] == list(SMALL_STORED) and record['recorded_dims'] == list(SMALL_RECORDED)
        assert record['max_band_mae'] == rp.MATCH_MAX_BAND_MAE and record['max_tile_mae'] == rp.MATCH_MAX_TILE_MAE

    def test_no_record_for_a_swap_whose_save_failed(self, tmp_path, monkeypatch, small_truncation):
        truth = noise()
        store_truncated(tmp_path, truth)
        real_save = Image.Image.save

        def only_the_panorama_fails(self, fp, *args, **kwargs):
            if str(fp).endswith('.jpg.part'):
                raise OSError(28, 'No space left on device')
            return real_save(self, fp, *args, **kwargs)

        monkeypatch.setattr(Image.Image, 'save', only_the_panorama_fails)
        serve(monkeypatch, truth)

        counts = recover(tmp_path, [recorded()], measure=True)

        assert counts['transient_failures'] == 1
        assert not (tmp_path / rp.TRUNCATED_MEASUREMENTS_FILENAME).exists()

    def test_the_mode_writes_its_own_file_not_the_fover_one(self, tmp_path, monkeypatch, small_truncation):
        """The two record schemas differ, and reports/scripts/refetch_pilot.py reads the fover file (#275 review)."""
        truth = noise()
        store_truncated(tmp_path, truth)
        serve(monkeypatch, truth)

        recover(tmp_path, [recorded()], measure=True)

        assert rp.TRUNCATED_MEASUREMENTS_FILENAME != rp.MEASUREMENTS_FILENAME
        assert not (tmp_path / rp.MEASUREMENTS_FILENAME).exists()
        assert len(self.records(tmp_path)) == 1

    def test_the_numbers_the_pilot_reads_are_pinned_by_value(self, tmp_path, monkeypatch, small_truncation):
        """#275 review S4: below_band_mae and tile_frac_over_8 are what the pilot sets MATCH_MAX_TILE_MAE and
        the near-ground question from. One tile in the band and every row below it are replaced with other
        noise; everything else is the stored picture. Kills `below_mae = 0.0` and a MATCH_PIXEL_DIFF of 80."""
        truth = noise()
        store_truncated(tmp_path, truth)
        fresh = truth.copy()
        changed = (3, 2)                                   # (column, row) of the changed tile in the band
        fresh.paste(noise(9, (SMALL_TILE, SMALL_TILE)),
                    (SMALL_TILE * changed[0], SMALL_BAND[0] + SMALL_TILE * changed[1]))
        fresh.paste(noise(10, (SMALL_RECORDED[0], SMALL_RECORDED[1] - SMALL_BAND[1])), (0, SMALL_BAND[1]))
        serve(monkeypatch, fresh)

        assert recover(tmp_path, [recorded()], measure=True)['mismatch'] == 1

        (record,) = self.records(tmp_path)
        grid = record['tile_frac_over_8']
        # Two independent uniform noises differ by more than 8 on ~94% of pixels, and by more than 80 on ~40%.
        assert grid[changed[1]][changed[0]] == pytest.approx(0.94, abs=0.03)
        assert sum(v for row in grid for v in row) == pytest.approx(grid[changed[1]][changed[0]])
        # Independent uniform noise: the expected |difference| is ~85 luma levels before JPEG; well above 40.
        assert record['below_band_mae'] > 40
        assert record['band_mae_raw'] > rp.MATCH_MAX_BAND_MAE

    def test_an_unchanged_ground_reads_zero(self, tmp_path, monkeypatch, small_truncation):
        truth = noise()
        store_truncated(tmp_path, truth)
        serve(monkeypatch, truth)

        recover(tmp_path, [recorded()], measure=True)

        (record,) = self.records(tmp_path)
        assert record['below_band_mae'] < 0.01
        assert all(v == 0 for row in record['tile_frac_over_8'] for v in row)


class TestRecoverTruncatedSideEffects:
    def test_it_never_touches_the_nightly_ledgers_or_the_depth_artifacts(self, tmp_path, monkeypatch,
                                                                         small_truncation):
        truth = noise()
        store_truncated(tmp_path, truth)
        sentinels = {'pano_id_log.csv': 'pano_id,downloaded,fetched_at\n%s,1,\n' % PANO,
                     'depth_log.csv': 'pano_id,status\n%s,saved\n' % PANO,
                     'log.csv': '2026-01-01,0,0,0,0,0\n'}
        for name, body in sentinels.items():
            (tmp_path / name).write_text(body)
        artifact = tmp_path / PANO[:2] / (PANO + '.depth.npz')
        artifact.write_bytes(b'depth artifact bytes')
        serve(monkeypatch, truth)

        assert recover(tmp_path, [recorded()])['recovered'] == 1

        for name, body in sentinels.items():
            assert (tmp_path / name).read_text() == body
        assert artifact.read_bytes() == b'depth artifact bytes'


class TestRecoverTruncatedCommandLine:
    def worklist(self, tmp_path, text):
        path = tmp_path / 'work.csv'
        path.write_text(text, encoding='utf8')
        return str(path)

    @pytest.mark.parametrize('extra', [['--from-store'], ['--worklist', 'w.csv', '--allow-dims-change']])
    def test_the_mode_refuses_the_flags_that_would_bypass_it(self, tmp_path, capsys, extra):
        with pytest.raises(SystemExit) as excinfo:
            rp.main([str(tmp_path), '--recover-truncated'] + extra)

        assert excinfo.value.code == 2
        assert '--recover-truncated' in capsys.readouterr().err

    def test_worklist_city_needs_a_worklist(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as excinfo:
            rp.main([str(tmp_path), '--from-store', '--worklist-city', 'columbus'])

        assert excinfo.value.code == 2

    def test_the_census_column_spelling_is_read_as_the_recorded_frame(self, tmp_path):
        path = self.worklist(tmp_path, 'city,pano_id,native_w,native_h,recorded_w,recorded_h,mtime,file_bytes\n'
                                       'columbus,abc,13312,6656,16384,8192,1700000000,123\n')

        assert rp.read_worklist(path, city='columbus') == [{'pano_id': 'abc', 'width': 16384, 'height': 8192}]

    def test_a_file_with_both_spellings_is_refused(self, tmp_path):
        path = self.worklist(tmp_path, 'pano_id,width,height,recorded_w,recorded_h\nabc,1,2,3,4\n')

        with pytest.raises(ValueError):
            rp.read_worklist(path)

    def test_worklist_city_filters_on_the_exact_string(self, tmp_path):
        path = self.worklist(tmp_path, 'city,pano_id,recorded_w,recorded_h\n'
                                       'columbus,abc,16384,8192\nColumbus,def,16384,8192\nseattle,ghi,16384,8192\n')

        assert [r['pano_id'] for r in rp.read_worklist(path, city='columbus')] == ['abc']

    def test_a_city_column_without_the_flag_is_refused(self, tmp_path):
        path = self.worklist(tmp_path, 'city,pano_id,recorded_w,recorded_h\ncolumbus,abc,16384,8192\n')

        with pytest.raises(ValueError) as exc:
            rp.read_worklist(path)
        assert '--worklist-city' in str(exc.value)

    def test_a_city_that_matches_no_row_is_refused(self, tmp_path):
        path = self.worklist(tmp_path, 'city,pano_id,recorded_w,recorded_h\ncolumbus,abc,16384,8192\n')

        with pytest.raises(ValueError) as exc:
            rp.read_worklist(path, city='columbus-oh')
        assert 'columbus-oh' in str(exc.value)

    def test_worklist_city_reaches_the_reader_through_main(self, tmp_path, monkeypatch, capsys):
        """Kills dropping `city=args.worklist_city` from main (#275 review)."""
        no_seams(monkeypatch)
        store_with_pano(tmp_path, dims=REAL_STORED)
        path = self.worklist(tmp_path, 'city,pano_id,recorded_w,recorded_h\n'
                                       'columbus,%s,16384,8192\nseattle,zzYYxxWWvvUUttSSrrQQ,16384,8192\n' % PANO)

        assert rp.main([str(tmp_path), '--worklist', path, '--worklist-city', 'columbus', '--recover-truncated',
                        '--dry-run']) == 0
        assert 'Considering 1 panorama(s)' in capsys.readouterr().out

    @pytest.mark.parametrize('header, city, says', [
        ('city,pano_id,recorded_w,recorded_h', 'columbus-oh', 'matches no row'),
        ('pano_id,recorded_w,recorded_h', 'columbus', "no 'city' column"),
    ])
    def test_a_city_mistake_is_a_usage_error_not_a_traceback(self, tmp_path, monkeypatch, capsys, header, city,
                                                             says):
        no_seams(monkeypatch)
        row = ('columbus,%s,16384,8192' if header.startswith('city') else '%s,16384,8192') % PANO
        path = self.worklist(tmp_path, header + '\n' + row + '\n')

        with pytest.raises(SystemExit) as excinfo:
            rp.main([str(tmp_path), '--worklist', path, '--worklist-city', city, '--recover-truncated', '--dry-run'])

        assert excinfo.value.code == 2
        err = capsys.readouterr().err
        assert city in err and says in err

    def test_the_dry_run_prints_the_candidates_mtime_range_and_months(self, tmp_path, monkeypatch, capsys):
        """D3: no mtime gate. A person reads this against the date the frame checks reached the box."""
        no_seams(monkeypatch)
        store_with_pano(tmp_path, 'aaBBccDDeeFFggHHiiJJ', dims=REAL_STORED, mtime='2026-03-14')
        store_with_pano(tmp_path, 'bbBBccDDeeFFggHHiiJJ', dims=REAL_STORED, mtime='2026-03-20')
        store_with_pano(tmp_path, 'zzYYxxWWvvUUttSSrrQQ', dims=REAL_STORED, mtime='2026-10-02')
        path = self.worklist(tmp_path, 'pano_id,recorded_w,recorded_h\n'
                                       'aaBBccDDeeFFggHHiiJJ,16384,8192\nbbBBccDDeeFFggHHiiJJ,16384,8192\n'
                                       'zzYYxxWWvvUUttSSrrQQ,16384,8192\n')

        assert rp.main([str(tmp_path), '--worklist', path, '--recover-truncated', '--dry-run']) == 0

        out = capsys.readouterr().out
        assert 'would_fetch' in out
        assert '2026-03-14' in out and '2026-10-02' in out
        assert re.search(r'2026-03\s+2\b', out) and re.search(r'2026-10\s+1\b', out)
        assert not (tmp_path / rp.LEDGER_FILENAME).exists()


class TestRecoverTruncatedAtTheShippedGeometry:
    """One end-to-end run at 13312x6656 -> 16384x8192, unpatched: the table, the band rows and the tile size
    are the shipped ones. About 1.0 GB peak RSS per pano at this geometry (953-1,032 MB measured after the #275
    reviews, from ~2.1 GB; ~1.2 GB with a display copy; a default-mode swap is 709 MB) and some seconds;
    smooth content keeps the JPEGs small."""

    def test_a_real_size_truncated_file_is_recovered(self, tmp_path, monkeypatch):
        small = noise(274, (256, 128))
        truth = small.resize(REAL_RECORDED, Image.BILINEAR)
        path = store_truncated(tmp_path, truth, stored=REAL_STORED)
        serve(monkeypatch, truth)

        counts = recover(tmp_path, [recorded(dims=REAL_RECORDED)])

        assert counts['recovered'] == 1
        assert rp.jpeg_dimensions(path) == REAL_RECORDED
