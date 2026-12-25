# !/usr/bin/python3
"""Re-fetch panoramas downloaded while the CBK URL still carried `fover`, to recover their polar-band
resolution (#73).

`fover=2` made CBK serve the polar rows of a zoom-5 grid as 256x256 bodies instead of 512x512 - 320 of 512
tiles on a 16384x8192 panorama - and the stitcher upscaled them 2x and pasted them. The parameter is gone
(#68), so new downloads are clean, but the scraper never revisits an existing image: `download_single_pano`
short-circuits on file existence and the ledger row is permanent. So every panorama scraped before the fix
keeps its half-resolution polar caps forever unless something re-fetches it deliberately. This is that
something, on the same model as migrate_depth_artifacts.py: offline, idempotent, and safe to re-run.

**It repairs; it never backfills.** A panorama with no image on disk is skipped, not downloaded -
DownloadRunner.py owns that, with the ledger semantics that go with it. Nothing here writes
`pano_id_log.csv`, `depth_log.csv`, `log.csv`, or any depth artifact.

**It replaces a stored panorama only when the replacement is strictly better**, which is the whole design.
About half of the labelled panoramas in the store no longer exist at Google (47.9% survival, measured in
reports/2026-08-09-photometa-census.md), so for a large fraction of any work-list the file on disk is the
only copy that will ever exist. Every outcome below other than `replaced` and `recovered` leaves those bytes
untouched, and the swap itself goes through common.atomic_output_path.

Outcomes:

    absent        no .jpg on disk - nothing to repair
    unreadable    the stored file is not a readable JPEG; left for a human rather than papered over
    not_affected  the stored frame implies a max zoom below 5, and the band is a zoom-5-only effect
    already_clean the file was written after --fixed-after, so it never carried `fover`
    dims_changed  the work-list's frame disagrees with the stored one; see --allow-dims-change
    kept_original a #185 Part 2 `<pano_id>.native` sits beside the stored file, which is a copy resampled from
                  it; swapping the copy alone would leave the two disagreeing, so it is never fetched
    gone          Google no longer serves this panorama at any zoom
    frame_grew    Google serves this panorama larger than the stored frame, so it would fetch a CROP of it
    frame_shrank  Google serves this panorama SMALLER than the stored frame (#181). Not swapped, not
                  ledgered (asked again next pass), and not a failure
    upscaled      only a fallback zoom was available - swapping would be a 4x DOWNGRADE
    undersized    a tile still came back below 512px: the request is costing resolution again (#73). Not
                  swapped, not ledgered, and three in a row stop the run with a nonzero exit
    too_black     the fresh stitch has more black than a real panorama does; refused
    replaced      swapped in

--recover-truncated (#274) adds three:

    not_truncated the row is not the 13312x6656-stored, 16384x8192-recorded pair; zero requests
    recovered     the fresh stitch's top-left matched the stored file, so it was swapped in at the recorded frame
    mismatch      it did not match - a re-render, or a stored file that is not a clean corner - so the stored
                  file is kept

The first six, and not_truncated, cost zero HTTP requests and are recomputed from the store on every run
rather than ledgered.
That is what keeps a pass over a large store cheap, makes a re-run after a completed sweep free even if the
ledger is lost, and means a flag such as --fixed-after can be corrected later without scrubbing anything.
The rest cost requests, and every one of them except `undersized` and `frame_shrank` is remembered in
`<storage_path>/refetch_log.csv` (a row means permanent, exactly as the two nightly ledgers do it; anything
transient is counted and left unledgered so it retries).

Usage:
    python3 refetch_panos.py <storage_path> (--worklist <csv[.gz]> | --from-store) [options]
"""

import argparse
import csv
import gzip
import io
import json
import logging
import os
import random
import signal
import sys
import time
from collections import Counter, namedtuple

from downloaders import gsv
from downloaders import common
from downloaders.common import (atomic_output_path, jpeg_dimensions, walk_store_panos,
                                write_downscaled_sidecar)
from sidewalk_panorama_tools import gsv_tiles

# The band was only ever a zoom-5 effect: a panorama whose own max zoom is 3 or 4 was served at full size at
# every level (measured on a 2007 DC panorama in reports/2026-08-07-cbk-tile-resolution.md, finding 1). So a
# stored frame narrow enough to have been a max-zoom-3 download has nothing to recover, and is skipped
# without spending a request.
AFFECTED_MIN_ZOOM = 5

# `fover` was dropped from CBK_BASE_URL on 2026-08-07 (#68, c704b3f). A stored file written at or after the
# date the fix reached the scraper box was fetched without it and is already at full resolution. The default
# is the merge date; --fixed-after exists because deployment is not merge, and only the operator knows when
# the box actually picked the fix up. Erring late costs a wasted re-fetch; erring early would skip files that
# do need repair, so the default is deliberately the EARLIEST defensible date.
DEFAULT_FIXED_AFTER = '2026-08-07'

# A stitched frame with more exactly-black pixels than this is refused. Much tighter than the stitcher's own
# STITCH_MAX_BLACK_FRACTION (0.5), and deliberately: that one asks "is this imagery at all", while this one
# asks "is this good enough to overwrite a panorama we already have". The repo's real 13312x6656 sample is
# 0.0% exactly-black. It was written for a stored frame larger than what Google actually serves (a 32x16 grid
# for a panorama Google holds at 26x13: the out-of-range tiles come back black, 34% of the frame, under a 50%
# limit). Since #181 that case never reaches the fan-out - frame_covers_pano refuses it as `frame_shrank` - so
# this is the backstop for any other mostly black stitch.
MAX_BLACK_FRACTION = 0.02

# Stop after this many consecutive transient failures rather than spending the rest of the budget on a wall -
# the depth phase's breaker (gsv.DEPTH_MAX_CONSECUTIVE_FAILURES), for the same reason. Lower than depth's 25
# because one pano here is ~512 requests rather than one.
MAX_CONSECUTIVE_FAILURES = 5

LEDGER_FILENAME = 'refetch_log.csv'
MEASUREMENTS_FILENAME = 'refetch_measurements.jsonl'
# --recover-truncated's records have another schema (#275 review), so they never share the fover file that
# reports/scripts/refetch_pilot.py reads.
TRUNCATED_MEASUREMENTS_FILENAME = 'refetch_truncated_measurements.jsonl'
LOG_FILENAME = 'refetch.log'

# Every outcome the pass can reach, in the order the summary prints them. Everything else that can happen is
# an exception, which is transient by construction.
OUTCOMES = ('absent', 'unreadable', 'not_affected', 'already_clean', 'dims_changed', 'kept_original',
            'not_truncated', 'gone', 'frame_grew', 'frame_shrank', 'upscaled', 'undersized', 'too_black', 'replaced',
            'recovered', 'mismatch')

# The outcomes the ledger remembers, so a later run never re-attempts them: the ones that cost requests to
# reach, and whose answer is a property of the panorama or of Google. The zero-request outcomes are
# deliberately NOT here. Each is recomputed from the store in microseconds, so remembering one buys nothing -
# and two of them are properties of the FLAGS rather than the panorama: `already_clean` moves with
# --fixed-after, `dims_changed` with --allow-dims-change and whichever work-list was passed. Ledgering them
# would lock a run's flag values in: run once with the default --fixed-after, learn the box picked the fix up
# two weeks later, re-run with the right date - and every file in that window would be skipped for good.
# `too_black` does move with --max-black, but it cost a full fan-out to learn, so it is kept. `undersized` is
# the other exclusion, for the reason MAX_CONSECUTIVE_UNDERSIZED gives. So is `frame_shrank` (#181): it is a
# fact about the stored file, whose frame is larger than the pano's (a pano's frame does not change, #217), so
# a swap or a hand repair of that file changes the answer, and at five requests asking again next pass is
# cheap. It is still an ANSWER, not a transient failure - it never feeds MAX_CONSECUTIVE_FAILURES or the exit
# code, or a work-list made of
# these would stop every pass after five of them.
#
# --recover-truncated's two answers are ledgered too (#274): `recovered` is a swap like `replaced`, and
# `mismatch` cost a full fan-out to learn. `not_truncated` is zero-request and is not.
LEDGERED_OUTCOMES = ('gone', 'frame_grew', 'upscaled', 'too_black', 'replaced', 'recovered', 'mismatch')

# The ledgered statuses --recover-truncated looks past. `frame_grew` is the verdict every truncated file got
# from the default mode, which fetched at the stored 13312 frame; the mode fetches at the recorded frame, so
# that verdict is not an answer to the question it asks. Every other status still blocks the pano.
RECOVER_REOPENS = ('frame_grew',)

# `undersized` is #73's tripwire. With `fover` gone no tile should ever come back below 512px, so one that
# does means some request parameter is costing resolution again - a property of the REQUEST, not of the
# panorama. So it is not ledgered (a permanent row per pano would burn the whole work-list against a bug in
# the URL, and exit 0 while doing it), and this many in a row stops the run with a nonzero exit, the way
# consecutive transient failures do. Three rather than one because a single panorama served small for its
# own reasons is not impossible; three consecutive fan-outs is not that. Only outcomes that reached a fan-out
# reset the count - `gone` and `frame_grew` never fetched a tile, so they say nothing either way.
MAX_CONSECUTIVE_UNDERSIZED = 3
FAN_OUT_OUTCOMES = ('upscaled', 'undersized', 'too_black', 'replaced', 'recovered', 'mismatch')

# Tile rows CBK served at half size, per pano height: (first full-res row, last full-res row inclusive, rows
# in the grid). Measured, not assumed - the full-grid sweeps in tests/fixtures/tiles/fover_band_map.json,
# which tests/test_gsv_tile_contract.py pins. Same table as reports/scripts/pano_y_histogram.py's BAND_ROWS,
# and a test asserts the two agree: they are the same measurement read for two different purposes, and a
# re-capture that moved the band must not leave one of them quietly stale.
BAND_ROWS = {8192: (5, 10, 16), 6656: (4, 8, 13)}

# --recover-truncated (#274). A stored 13312x6656 file of a pano recorded and served at 16384x8192 is the
# top-left 26x13 tiles of the 32x16 grid: in 2020-21 the downloader sized a non-Seattle pano's grid at 13312x6656
# - its own hardcoded default from 2021-03-19, before that Google's XML metadata or the same default as its
# fallback - and saved the corner (reports/2026-12-21-truncated-panos-postmortem.md). A pano's frame does not
# change (#217), so the record is right and the file is wrong.
#
# Keyed by (stored frame, recorded frame), and only the exact pair (decision D1 on #274, provisional). A
# sub-grid claim holds only when both frames resolve to the same zoom - an 8192x4096 file of a 16384 pano is
# a zoom-4 full pano, not a corner - and only this pair has measured band rows and a measured null. Adding a
# pair is a row here plus its evidence.
#
# band_rows is the horizon band of the RECORDED height (BAND_ROWS[8192], tile rows 5-10): the stored tiles are
# the true pano's, so rows 0-4 and 11-12 of the stored file may be `fover`-halved and are not compared.
TruncationGeometry = namedtuple('TruncationGeometry', 'tile band_rows')
TRUNCATED_FRAMES = {
    ((13312, 6656), (16384, 8192)): TruncationGeometry(
        tile=gsv_tiles.TILE_SIZE,
        band_rows=(BAND_ROWS[8192][0] * gsv_tiles.TILE_SIZE, (BAND_ROWS[8192][1] + 1) * gsv_tiles.TILE_SIZE)),
}

# The match gate's thresholds, on luma MAE between the stored file and the fresh stitch re-encoded by the same
# save the swap uses. Module constants, not flags: the pilot report sets them (decision D2 on #274).
#
# MATCH_MAX_BAND_MAE: the geometric midpoint of the two populations in reports/2026-09-06-rerender-probe.md -
# horizon MAE <= 0.0742 on 59 same-rendering panos, >= 3.3823 on 19 re-rendered ones, saved file against
# saved file. That is why the gate recompresses: stored-against-raw reads 0.5-1.9 on the same pictures
# (reports/2026-09-05-fover-refetch-pilot.md), about 1.9x from the re-rendered ones rather than 45.6x.
# A test reads the committed JSON and asserts this lies strictly between the two.
#
# MATCH_MAX_TILE_MAE: the worst 512-px tile over the band (26x6 of them). NO committed measurement backs this
# value; the nearest is a null maximum of 0.376 over 16 sampled 1024-px windows per pano. It errs towards
# refusing, and the pilot report sets the final number before any production run.
MATCH_MAX_BAND_MAE = 0.5
MATCH_MAX_TILE_MAE = 1.5
# A pixel differing by more than this counts towards a tile's `tile_frac_over_8` in the --measure record.
MATCH_PIXEL_DIFF = 8


def band_pixel_rows(pano_height):
    """((bottom band top, bottom), (horizon band top, bottom)) in pixels, or None for an unswept geometry.

    The bottom band is the half-resolution region that matters: Sidewalk labels are ground features, and the
    top band holds two labels across both cities measured, both of them bad data. The horizon band is the
    control - CBK left those rows alone, so any difference measured there between the stored file and a
    fresh one is our own JPEG round-trip rather than recovered detail.
    """
    rows = BAND_ROWS.get(pano_height)
    if rows is None:
        return None
    first_full, last_full, _n_rows = rows
    return ((last_full + 1) * gsv_tiles.TILE_SIZE, pano_height), (first_full * gsv_tiles.TILE_SIZE,
                                                                  (last_full + 1) * gsv_tiles.TILE_SIZE)


def _parse_fixed_after(value):
    """argparse type= for --fixed-after: a YYYY-MM-DD date, as a POSIX timestamp at local midnight."""
    try:
        parsed = time.strptime(value, '%Y-%m-%d')
    except ValueError:
        raise argparse.ArgumentTypeError('expected a YYYY-MM-DD date, got %r' % (value,))
    return time.mktime(parsed)


def build_parser():
    parser = argparse.ArgumentParser(
        description='Re-fetch panoramas downloaded while the CBK URL carried `fover`, recovering the polar-'
                    'band resolution it cost (#73). Idempotent: a panorama with a permanent outcome in '
                    'refetch_log.csv is never re-attempted (--recover-truncated looks past `frame_grew`), and '
                    'every outcome but `replaced` and `recovered` leaves the stored file byte-for-byte '
                    'untouched.')
    parser.add_argument('storage_path',
                        help='Root of the pano store - the directory holding the 2-char shard dirs.')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--worklist', metavar='CSV',
                        help='CSV (optionally .gz) of panoramas to repair; needs a pano_id column, and uses '
                             'width/height when present. Generate one with '
                             'reports/scripts/pano_y_histogram.py --write-worklist.')
    source.add_argument('--from-store', action='store_true',
                        help='Walk the store instead of reading a work-list - every stored panorama is a '
                             'candidate. Far larger than a work-list; see docs/ops.md for the cost.')
    parser.add_argument('--sample', type=int, default=None, metavar='N',
                        help='Consider a random N of the candidates. For pilots.')
    parser.add_argument('--dry-run', action='store_true',
                        help='Report the outcome of every zero-request decision and stop there; makes no '
                             'HTTP requests, writes nothing.')
    parser.add_argument('--max-runtime', type=float, default=None, metavar='MINUTES',
                        help='Stop starting new panoramas after this many minutes.')
    parser.add_argument('--max-panos', type=int, default=None, metavar='N',
                        help='Stop after fetching N panoramas this run (zero-request decisions do not '
                             'count).')
    parser.add_argument('--min-pano-interval', type=float, default=0.0, metavar='SECONDS',
                        help='Minimum seconds between the START of one panorama fetch and the next. One '
                             'panorama is ~512 tile requests, so this is the throttle that matters.')
    parser.add_argument('--fixed-after', type=_parse_fixed_after, default=DEFAULT_FIXED_AFTER,
                        metavar='YYYY-MM-DD',
                        help='A stored file modified on or after this date was downloaded without `fover` '
                             'and is skipped. Set it to the date the fix reached the scraper box. '
                             'Default %s (the date it was merged).' % DEFAULT_FIXED_AFTER)
    parser.add_argument('--allow-dims-change', action='store_true',
                        help='Fetch at the WORK-LIST\'s frame rather than the stored file\'s, and accept a '
                             'panorama whose dimensions change. Off by default: recovering polar resolution '
                             'and re-framing a panorama are different decisions, and the second one moves '
                             'every label\'s pixel coordinates relative to the image.')
    parser.add_argument('--max-black', type=float, default=MAX_BLACK_FRACTION, metavar='FRACTION',
                        help='Refuse a fresh stitch with more than this fraction of exactly-black pixels. '
                             'Default %g.' % MAX_BLACK_FRACTION)
    parser.add_argument('--measure', action='store_true',
                        help='Record what each swap actually recovered to %s, one line per swapped '
                             'panorama, written as the swap lands. Decodes the stored frame as well as the '
                             'fresh one, so it roughly doubles peak memory - meant for a pilot, not a bulk '
                             'pass. Under --recover-truncated, one line per recovered OR mismatch panorama, to '
                             '%s.' % (MEASUREMENTS_FILENAME, TRUNCATED_MEASUREMENTS_FILENAME))
    parser.add_argument('--recover-truncated', action='store_true',
                        help='Recover stored 13312x6656 files of panos recorded at 16384x8192 (#274): fetch '
                             'at the work-list\'s recorded frame and swap only if the fresh stitch\'s top-left '
                             'matches the stored file. Every other row is not_truncated. Needs --worklist; '
                             'not with --allow-dims-change. Bypasses --fixed-after. See docs/ops.md.')
    parser.add_argument('--worklist-city', metavar='CITY',
                        help='Keep only the work-list rows whose `city` column is exactly CITY. Required when '
                             'the work-list has a `city` column (the all-city census does).')
    return parser


def validate_args(parser, args):
    """The flag combinations argparse cannot express; each one is a parser error (exit 2).

    --recover-truncated reads the recorded frame from a work-list (the store has none), and
    --allow-dims-change would fetch the same pair with no match gate.
    """
    if args.recover_truncated and args.from_store:
        parser.error('--recover-truncated needs --worklist (the recorded frame); not allowed with --from-store')
    if args.recover_truncated and args.allow_dims_change:
        parser.error('--recover-truncated is not allowed with --allow-dims-change, which would swap the same '
                     'files without the match gate')
    if args.worklist_city is not None and args.from_store:
        parser.error('--worklist-city filters a --worklist; not allowed with --from-store')


def configure_logging(log_path):
    """Rotating log on the store, next to scrape.log - never the CWD, for the reason DownloadRunner gives.

    `None` logs to stderr instead, with no file opened anywhere: --dry-run promises to write nothing to the
    store, and a RotatingFileHandler creates its file the moment it is constructed.
    """
    fallback_error = None
    if log_path is None:
        handler = logging.StreamHandler()
    else:
        try:
            handler = common.GroupWritableRotatingFileHandler(log_path, maxBytes=10 * 1024 * 1024,
                                                              backupCount=3)
        except OSError as e:
            handler = logging.StreamHandler()
            fallback_error = e
    handler.setFormatter(logging.Formatter(logging.BASIC_FORMAT))
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    if fallback_error is not None:
        logging.warning("Could not open %s (%s); logging to stderr for this run", log_path, fallback_error)
    logging.getLogger('urllib3').setLevel(logging.WARNING)


def read_worklist(path, city=None):
    """Panorama dicts from a work-list CSV, which may be gzipped. Dedupes on pano_id, keeping the first.

    Read with `csv`, not pandas, and deliberately: pano_id must never take its type from what the ids happen
    to look like. An all-numeric column infers int64 and a single blank cell infers float64, whose str() mints
    ids like '1.23e+14' - the #46 bug class that both runners are pinned against. `csv` gives strings, always.

    width/height are carried through when present so --allow-dims-change has a frame to fetch at; they are
    optional because the stored file's own header is the default source. For --recover-truncated they are the
    pano's RECORDED frame, and the census's spelling, recorded_w/recorded_h, is read as the same two columns
    (#274); a file carrying both spellings is refused rather than guessed at. Its other columns (native_w,
    native_h, mtime, file_bytes) are ignored: the stored header and mtime are re-read at run time.

    `city` keeps only the rows whose `city` column is exactly that string. A file with a `city` column and no
    `city` given is refused, and so is a `city` that matches no row: the census's city strings are not known
    to equal the store's folder ids, and a silent empty pass would read as a clean one.
    """
    opener = gzip.open if path.endswith('.gz') else open
    rows, seen = [], set()
    with opener(path, 'rt', newline='', encoding='utf8') as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or 'pano_id' not in reader.fieldnames:
            raise ValueError("%s has no 'pano_id' column; found %r" % (path, reader.fieldnames))
        fields = set(reader.fieldnames)
        if fields & {'width', 'height'} and fields & {'recorded_w', 'recorded_h'}:
            raise ValueError("%s has both width/height and recorded_w/recorded_h columns; keep one pair"
                             % (path,))
        dim_columns = (('width', 'recorded_w'), ('height', 'recorded_h'))
        if 'city' in fields and city is None:
            raise ValueError("%s has a 'city' column; pass --worklist-city to choose one" % (path,))
        if city is not None and 'city' not in fields:
            raise ValueError("--worklist-city %r given, but %s has no 'city' column" % (city, path))
        matched_city = False
        for row in reader:
            if city is not None:
                if row.get('city') != city:
                    continue
                matched_city = True
            pano_id = (row.get('pano_id') or '').strip()
            if not pano_id or pano_id in seen:
                continue
            seen.add(pano_id)
            if not common.is_pano_id(pano_id):
                # The id becomes a store path this pass may overwrite.
                print("WARNING - work-list id %.80r is not a provider id; skipped" % pano_id)
                logging.warning("work-list id %.80r is not a provider id; skipped", pano_id)
                continue
            record = {'pano_id': pano_id}
            for key, alias in dim_columns:
                value = (row.get(key) or row.get(alias) or '').strip()
                if value:
                    try:
                        record[key] = int(float(value))
                    except (ValueError, OverflowError):
                        # OverflowError is int(float('inf')): a junk cell, not a reason to strand the rows
                        # after it.
                        pass
            rows.append(record)
    if city is not None and not matched_city:
        raise ValueError("--worklist-city %r matches no row of %s (the match is exact)" % (city, path))
    return rows


def walk_store(storage_path):
    """Every stored panorama, as work-list records with no dims (the stored header is the source).

    The filter itself is downloaders.common.walk_store_panos - one definition, shared with the #115 backfill,
    because what it excludes is easy for a second copy to forget. Anything carrying a .jpg suffix under the
    root that is not `<2 chars>/<id>.jpg` (a crops tree, a stray file at the top level, a `.w8192.jpg`
    display copy beside its pano) is not a panorama, and listing it would hand decide_without_fetching an id
    whose reconstructed path does not exist: an `absent` for something that was never a pano, one summary
    line of noise per file.
    """
    return [{'pano_id': os.path.basename(path)[:-len('.jpg')]} for path in walk_store_panos(storage_path)]


def load_ledger(ledger_path):
    """Every pano id with a ledgered outcome already recorded. See load_ledger_statuses."""
    return set(load_ledger_statuses(ledger_path))


def load_ledger_statuses(ledger_path):
    """{pano_id: set of ledgered statuses}, for --recover-truncated, which looks past some of them (#274).

    Row-tolerant on the model of gsv._load_depth_log and DownloadRunner.progress_check: a line torn by a
    crash mid-append is skipped, so a damaged ledger costs a few re-attempted panoramas rather than crashing
    every future run (#55). A status outside LEDGERED_OUTCOMES is also skipped - an unrecognised one from a
    newer version of this script, or a zero-request outcome from an older version that still wrote them -
    so the ledger degrades to re-examining those panoramas, which is safe because every gate is re-run and
    the zero-request ones cost nothing.
    """
    resolved = {}
    if not os.path.isfile(ledger_path):
        return resolved
    with open(ledger_path, newline='') as f:
        for row in csv.reader(f):
            if len(row) != 2 or row[0] == 'pano_id' or row[1] not in LEDGERED_OUTCOMES:
                continue
            resolved.setdefault(row[0], set()).add(row[1])
    return resolved


def blocks(statuses, recover_truncated):
    """Whether a pano with these ledgered statuses is skipped. In --recover-truncated, only a pano whose every
    status is in RECOVER_REOPENS is asked again; otherwise any status blocks, as it always has."""
    if not statuses:
        return False
    return not (recover_truncated and statuses <= set(RECOVER_REOPENS))


def _luma_band(image, top, bottom):
    """The (top, bottom) horizontal strip of `image` as a float32 luma array."""
    import numpy as np
    return np.asarray(image.crop((0, top, image.width, bottom)).convert('L'), dtype=np.float32)


def _halve_and_restore(strip):
    """`strip` at half scale and back, as an array - the detail halving that region would destroy.

    This is the metric the fover investigation used per tile row (fover_band_map.json's halving_cost_by_row),
    applied to a whole band so the two are directly comparable.
    """
    import numpy as np
    from PIL import Image
    small = Image.fromarray(strip.astype('uint8')).resize(
        (max(1, strip.shape[1] // 2), max(1, strip.shape[0] // 2)), Image.LANCZOS)
    restored = small.resize((strip.shape[1], strip.shape[0]), Image.LANCZOS)
    return np.asarray(restored, dtype=np.float32)


def measure_recovery(old_image, new_image):
    """What a re-fetch actually recovered, in both bands, or None for an unswept geometry.

    Three numbers per band, and the interpretation depends on all three together:

      mae_old_vs_new       how much the stored frame and the fresh one differ.
      halve_restore_new    how much detail halving THIS band would destroy - the ceiling on what `fover`
                           could have cost here, measured on this panorama rather than assumed.
      (the horizon band)   the control. CBK served those rows at full size in both eras, so whatever
                           mae_old_vs_new reads there is our own JPEG round-trip and nothing else.

    So the recovered detail is the bottom band's mae_old_vs_new MINUS the horizon band's - which is the one
    number the re-download decision actually turns on, and the one nobody has measured. Reported per panorama
    rather than aggregated here: the aggregation is a study (reports/scripts/), not an ops tool's job.
    """
    bands = band_pixel_rows(new_image.height)
    if bands is None or old_image.size != new_image.size:
        return None
    out = {}
    for name, (top, bottom) in zip(('bottom', 'horizon'), bands):
        old_strip = _luma_band(old_image, top, bottom)
        new_strip = _luma_band(new_image, top, bottom)
        out[name] = {
            'rows_px': [top, bottom],
            'mae_old_vs_new': float(abs(old_strip - new_strip).mean()),
            'halve_restore_new': float(abs(new_strip - _halve_and_restore(new_strip)).mean()),
        }
    out['recovered_above_noise'] = round(
        out['bottom']['mae_old_vs_new'] - out['horizon']['mae_old_vs_new'], 6)
    return out


def _save_pano(image, fp):
    """The one JPEG encode a swap writes - and the one the match gate re-encodes the fresh band with, so the
    gate compares saved file against saved file (see MATCH_MAX_BAND_MAE)."""
    image.save(fp, 'jpeg')


def _luma_of_file(fp):
    """A JPEG's luma as a uint8 array, decoded luma-only (`draft('L')`): no chroma upsampling, so a band
    re-encoded alone decodes to exactly the luma it has inside a whole-frame encode when its edges are
    MCU-aligned. uint8, not float: a 13312x6656 file is 89 MB this way and 354 MB as float32 (#275 review)."""
    import numpy as np
    from PIL import Image
    with Image.open(fp) as image:
        image.draft('L', image.size)
        # After draft('L') a JPEG is already 'L'; convert() would copy it, one more 89 MB raster at peak.
        luma = image if image.mode == 'L' else image.convert('L')
        size = luma.size
        # frombuffer over tobytes(), not asarray(): asarray copies the bytes into a second array, one more
        # 89 MB raster at peak. The result is read-only, which every caller is.
        data = luma.tobytes()
        del luma
        return np.frombuffer(data, dtype=np.uint8).reshape(size[1], size[0])


def _abs_diff(a, b):
    """|a - b| of two uint8 arrays, as uint8 (it is at most 255): one int16 temporary, never a float copy."""
    import numpy as np
    out = np.subtract(a, b, dtype=np.int16)
    np.abs(out, out=out)
    return out.astype(np.uint8)


def _recompressed_luma(image, box):
    """The luma of `image.crop(box)` after one trip through _save_pano."""
    buf = io.BytesIO()
    _save_pano(image.crop(box), buf)
    buf.seek(0)
    return _luma_of_file(buf)


def match_truncated(stored_luma, fresh_image, band_rows, tile, max_band_mae=None, max_tile_mae=None,
                    detail=False):
    """Is the stored file the top-left corner of `fresh_image`? The --recover-truncated gate (#274). Pure.

    Compares rows `band_rows` of the stored luma (the whole stored file, H x W, uint8) with the same rows of the
    fresh stitch's top-left W columns, re-encoded through _save_pano and decoded luma-only, so both sides are
    saved files. A match needs both the band's mean absolute difference <= max_band_mae and its worst
    `tile` x `tile` block <= max_tile_mae.

    @return dict: match (bool), band_mae (recompressed, the gated number) and worst_tile_mae; with `detail`
            (--measure) also band_mae_raw (stored against the unsaved stitch) and tile_frac_over_8 (per tile,
            the fraction of pixels differing by more than MATCH_PIXEL_DIFF, a list of rows), which nothing
            else reads and which cost a raster each.
    @raise  ValueError when `tile` is not positive, the band is empty or runs past the stored file, or `tile`
            does not divide both the band's height and the stored width: a partial strip would be dropped from
            the tile check. Every TRUNCATED_FRAMES row is tested to divide.

    What it does not see: a local change under about max_tile_mae over a tile, and anything outside the band
    (54% of a 13312x6656 file, the near ground included). docs/ops.md says so too.
    """
    import numpy as np
    max_band_mae = MATCH_MAX_BAND_MAE if max_band_mae is None else max_band_mae
    max_tile_mae = MATCH_MAX_TILE_MAE if max_tile_mae is None else max_tile_mae
    top, bottom = band_rows
    width = stored_luma.shape[1]
    if tile <= 0 or not 0 <= top < bottom <= stored_luma.shape[0]:
        raise ValueError('band rows %r with tile %d do not fit a file %d rows high'
                         % (band_rows, tile, stored_luma.shape[0]))
    if (bottom - top) % tile or width % tile:
        raise ValueError('tile %d does not divide the %dx%d band' % (tile, width, bottom - top))
    rows, cols = (bottom - top) // tile, width // tile
    # One tile row at a time (#275 review, memory): each strip is MCU-aligned, so re-encoding it alone gives
    # the same luma as re-encoding the whole band, and the RGB crop, its encode and its diff are 1/rows the size.
    tile_sums = np.zeros((rows, cols), dtype=np.float64)
    tile_over = np.zeros((rows, cols), dtype=np.float64)
    raw_sum = 0.0
    for r in range(rows):
        y0, y1 = top + r * tile, top + (r + 1) * tile
        stored_strip = stored_luma[y0:y1]
        diff = _abs_diff(stored_strip, _recompressed_luma(fresh_image, (0, y0, width, y1)))
        tile_sums[r] = diff.reshape(tile, cols, tile).sum(axis=(0, 2), dtype=np.float64)
        if detail:
            tile_over[r] = (diff > MATCH_PIXEL_DIFF).reshape(tile, cols, tile).sum(axis=(0, 2))
            raw = np.asarray(fresh_image.crop((0, y0, width, y1)).convert('L'), dtype=np.uint8)
            raw_sum += float(_abs_diff(stored_strip, raw).sum(dtype=np.float64))
    pixels_per_tile = float(tile * tile)
    band_mae = float(tile_sums.sum() / (pixels_per_tile * rows * cols))
    worst_tile = float((tile_sums / pixels_per_tile).max())
    result = {
        'match': band_mae <= max_band_mae and worst_tile <= max_tile_mae,
        'band_mae': band_mae,
        'worst_tile_mae': worst_tile,
    }
    if detail:
        result['band_mae_raw'] = raw_sum / (pixels_per_tile * rows * cols)
        result['tile_frac_over_8'] = [[round(float(v) / pixels_per_tile, 6) for v in row] for row in tile_over]
    return result


def _stored_path(storage_path, pano_id):
    return os.path.join(storage_path, pano_id[:2], pano_id + '.jpg')


def decide_without_fetching(storage_path, record, fixed_after, allow_dims_change, recover_truncated=False):
    """Everything knowable from the store alone: (outcome, fetch_dims).

    outcome is one of the zero-request statuses when the panorama needs no request at all, and None
    when it does; in that case fetch_dims is the (width, height) frame to fetch at. None of them is
    ledgered - see LEDGERED_OUTCOMES - so this runs again, for free, on every pass. `kept_original` (#185) is checked
    last, just before each return that would fetch, so the cheaper answers keep their order.

    The default frame is the STORED file's, not the work-list's. That is what keeps this pass to the thing
    that was actually agreed - recovering polar-band resolution inside the frame the store already has.
    Re-framing a panorama moves every label's pixel coordinates relative to the image and is a separate
    decision with its own evidence (the 4.6% measured in reports/2026-08-10-store-coverage.md), so a
    work-list frame that disagrees stops the panorama here unless the operator opted in.

    --recover-truncated (#274) asks one question instead: is this the pair in TRUNCATED_FRAMES (stored frame
    and work-list frame)? Anything else is `not_truncated`. A pair whose stored file is cut short is
    `unreadable` - its header still reports the pair, and the gate would decode it. The `not_affected` and
    `already_clean` gates do not apply (the second would skip truncated files written after 2026-08-07), and
    the fetch is at the RECORDED frame. --allow-dims-change cannot reach the pair: it stays `dims_changed`.
    """
    path = _stored_path(storage_path, record['pano_id'])
    if not os.path.isfile(path):
        return 'absent', None

    stored_dims = jpeg_dimensions(path)
    if stored_dims is None:
        return 'unreadable', None

    listed_dims = (record.get('width'), record.get('height'))
    listed_dims = None if None in listed_dims else tuple(listed_dims)
    if recover_truncated:
        if (stored_dims, listed_dims) not in TRUNCATED_FRAMES:
            return 'not_truncated', None
        if common.stored_jpeg_verdict(path) == common.STORED_JPEG_INCOMPLETE:
            return 'unreadable', None
        if _has_kept_original(path):    # a copy of the whole pano, not a corner of it (#185)
            return 'kept_original', None
        return None, listed_dims

    if gsv_tiles._pano_max_zoom(stored_dims[0]) < AFFECTED_MIN_ZOOM:
        return 'not_affected', None

    if os.path.getmtime(path) >= fixed_after:
        return 'already_clean', None

    if listed_dims is not None and listed_dims != stored_dims:
        if not allow_dims_change:
            return 'dims_changed', None
        # Before the pair below: a copy resampled from a kept original can have exactly that pair of frames once
        # the app's record is corrected, and it is not a truncated file.
        if _has_kept_original(path):
            return 'kept_original', None
        if (stored_dims, listed_dims) in TRUNCATED_FRAMES:
            # Fetching this pair at the listed frame and swapping with no match gate is exactly the swap the
            # archive rule forbids: if Google re-rendered the pano, the stored corner is the only copy (#274).
            message = ("pano %s: stored %dx%d under a recorded %dx%d is a truncated file; --allow-dims-change "
                       "does not swap it - use --recover-truncated, which checks the match first"
                       % ((record['pano_id'],) + stored_dims + listed_dims))
            logging.warning("REFETCH: %s", message)
            print("REFETCH: %s" % (message,))
            return 'dims_changed', None
        return None, listed_dims

    if _has_kept_original(path):
        return 'kept_original', None
    return None, stored_dims


def _has_kept_original(path):
    """Whether a #185 Part 2 original sits beside the stored pano. Then the stored .jpg is a copy resampled from
    it, and swapping the copy alone would leave the two disagreeing - so the pano is refused at zero requests, as
    `kept_original`. One stat, and only for a pano that would otherwise spend requests."""
    return os.path.isfile(common.native_original_path(path))


def _refresh_display_copy(storage_path, pano_id, image):
    """Rewrite the #115 display copy from the imagery that just replaced the panorama's.

    Without this the sidecar is silently stale FOREVER, and nothing on the store can tell: the replacement's
    copy has exactly the dimensions the old copy has, so the sidecar keeps the width its name promises and
    downscale_panos' sweep reads it as current on every later pass. In the default mode every gate refuses a
    frame change (`frame_grew`, `dims_changed`); --recover-truncated's swap does change it (13312x6656 to
    16384x8192, #274), but downscaled_size gives 8192x4096 for both, so the same holds there. The viewer would go on serving a copy cut from precisely the
    imagery this pass was run to replace. Same shape as the crops this tool does not re-cut - but a crop is
    a separate artifact a human decides to re-cut, while the sidecar is a pure function of the panorama, and
    the raster it is a function of is in hand right here for nothing.

    NEVER CREATE, ALWAYS REFRESH. With common.WRITE_DISPLAY_COPIES off (2026-09-09) this writes only where a
    copy is already on the store - the nights the switch was on, plus anything downscale_panos.py was pointed
    at. That is the one asymmetry in the whole change, and it is the point: the switch says "stop making a
    new artifact nobody asked for", not "start lying in the one that already exists". Doing nothing here
    instead would re-introduce precisely the staleness the paragraph above describes, by choice, on the exact
    panoramas this pass rewrites.

    IF THE REWRITE FAILS, THE COPY IS DELETED (#122). Leaving it is the one outcome nothing can ever repair:
    downscale_panos.sidecar_is_current judges from dimensions alone, because a decode per panorama is the
    entire cost that sweep exists to avoid, and the copy's dimensions are the same either side of any swap
    this tool makes (the paragraph above) - so a copy left stale here has EXACTLY the dimensions the sweep
    expects, reads as `current` for ever, and the
    viewer serves the imagery this pass replaced. A MISSING copy, by contrast, is repaired by the next sweep,
    whenever one is run - nothing schedules downscale_panos.py - which sees it absent and cuts a fresh one
    from the new panorama; until then the web app serves the native file, which is correct, just larger.
    This is the only thing the tool ever deletes, and it does not break
    the no-destroy design, because that design is about PANORAMAS - ~52% of labelled ones exist nowhere
    else. A display copy is a derivative, a pure function of the panorama beside it, and the panorama it is
    a function of is the one that just landed. So the delete is gated as narrowly as the write it stands in
    for: only here, which runs only after a swap has landed (every refusal returns before it), and only the
    exact common.downscaled_sidecar_path for the current cap - never the panorama, never a copy at another
    cap, never anything else in the shard. The atomic write matters here: common.atomic_output_path renames
    into place only on success, so a failed rewrite always leaves the OLD file behind, never a torn one, and
    that old file is the thing being deleted.

    Never fatal, and for a sharper reason than in the downloaders: the swap has ALREADY landed. Raising here
    would leave the panorama unledgered, so the next run would spend another ~512 tile requests to redo a
    replacement that is already on disk. That holds for the delete too: if it fails, that is logged and this
    returns.

    Channels and levels. A delete that succeeded goes to the log only, at WARNING: the store is left in a
    state the next sweep repairs, whenever one is run, and until then it serves correct (native) imagery -
    not an error, and nothing to act on beyond the sweep someone runs anyway; stdout on this tool is its
    per-pano narrative plus the things someone must act on. A delete that FAILED is the one case that still
    needs a person - the copy is back to reading as current for ever, and no sweep will repair it - so it
    goes to both, at ERROR, the rule for a warning that matters: stdout for whoever is running the pass, the
    log for next week.
    """
    pano_path = _stored_path(storage_path, pano_id)
    sidecar = common.downscaled_sidecar_path(pano_path)
    if not common.WRITE_DISPLAY_COPIES and not os.path.exists(sidecar):
        return
    try:
        write_downscaled_sidecar(image, pano_path)
    except Exception as write_error:
        _discard_stale_display_copy(pano_id, sidecar, write_error)


def _discard_stale_display_copy(pano_id, sidecar, write_error):
    """Delete the copy a failed post-swap rewrite left behind; never raises. See _refresh_display_copy.

    A successful delete, and a copy that was never there, are logged at WARNING (the next sweep, whenever
    one is run, writes the copy - #153 m7, final F7); a delete that fails is logged at ERROR and printed,
    because only a person can clear it.
    """
    try:
        os.remove(sidecar)
    except FileNotFoundError:
        # The switch is on and there was no copy to begin with: nothing is stale, and the absence is what
        # the sweep fills. WARNING like the successful delete below, for the same reason (#153 final F7).
        logging.warning("REFETCH: pano %s: display copy not written after the swap: %r", pano_id, write_error)
    except Exception as remove_error:
        message = ("pano %s: display copy could not be rewritten after the swap (%r) and the stale copy could "
                   "not be deleted either (%r). It now reads as current to downscale_panos.py for ever: "
                   "delete %s by hand, then run downscale_panos.py."
                   % (pano_id, write_error, remove_error, sidecar))
        logging.error("REFETCH: %s", message)
        print("REFETCH: %s" % (message,))
    else:
        # WARNING, not ERROR: the store is in a state the next sweep repairs (#153 m7). Not "nothing to do"
        # either - nothing schedules downscale_panos.py, so the line says the copy returns only when one runs.
        logging.warning("REFETCH: pano %s: display copy could not be rewritten after the swap (%r), so the "
                        "stale copy %s was deleted. The next downscale_panos.py sweep, whenever one is run, "
                        "recreates it from the new panorama; until then the web app serves the native file.",
                        pano_id, write_error, sidecar)


def refetch_pano(storage_path, record, fetch_dims, max_black, measure, measurements, recover_truncated=False):
    """Fetch one panorama and swap it in if the replacement is strictly better.

    Returns an outcome string. Raises for anything transient - a failed tile, a mostly-black stitch, a
    storage error - so the caller counts it and leaves it unledgered, and it retries next run.

    With `measure`, the recovery record is computed against the stored bytes before the swap and appended
    to `measurements` only AFTER the swap has landed. A save that raises therefore leaves no record behind:
    the panorama is unledgered, the next run fetches and measures it again, and a record appended before the
    save would have made that panorama count twice in the pilot.

    With `recover_truncated` (#274) `fetch_dims` is the RECORDED frame, and after the same refusals the match
    gate decides between `recovered` and `mismatch` (_recover_truncated).
    """
    pano_id = record['pano_id']
    width, height = fetch_dims

    stored_luma = stored_stat = None
    if recover_truncated:
        # Decoded BEFORE any request (#275 review): a stored file whose header and end marker are whole but
        # whose body will not decode would otherwise fail after the ~512-tile fan-out, on every run. Here it
        # is `unreadable` at zero requests, as decide_without_fetching's whole-file check would have made it.
        # The stat, taken first, is what _recover_truncated checks the file against before it judges or swaps.
        path = _stored_path(storage_path, pano_id)
        stored_stat = os.stat(path)
        try:
            stored_luma = _luma_of_file(path)
        except (OSError, SyntaxError, ValueError) as e:
            if isinstance(e, OSError) and e.errno is not None:
                # An OS error (EIO, EACCES, the file gone) says nothing about the file's bytes: transient, so
                # the run's failure count and breaker see it and the pano is retried. Pillow's decode errors
                # are OSErrors with no errno (#275 review 2).
                raise
            logging.warning("REFETCH: pano %s: stored file will not decode (%s); unreadable", pano_id, e)
            return 'unreadable'

    # The zoom from the two-tile probe alone, never photometa (#74 review item 2): see gsv.resolve_zoom_and_dims.
    resolved = gsv.resolve_zoom_and_dims({'pano_id': pano_id, 'width': width, 'height': height})
    if resolved is None:
        # Google answers a black tile at every zoom for an id it has retired. Permanent, and the number the
        # whole retirement argument rests on - ~52% of labelled panoramas, per the photometa census.
        return 'gone'
    _width, _height, zoom = resolved

    try:
        covers = gsv.frame_covers_pano(pano_id, width, height, zoom)
    except gsv.FrameDisagreementError as smaller:
        # Google serves this pano SMALLER than the stored frame (#181): the grid's own last column is
        # black, and the stitch would be ~34% black. An answer about the pano, not a wall, so it is returned
        # rather than raised - a raise would feed the consecutive-failure breaker. Not ledgered by
        # refetch_store; both channels, since it is worth a person's look. WARNING, not the ERROR the nightly
        # arm and `undersized` use: it is an answer about the pano, not a tripwire and not a wall.
        logging.warning("REFETCH: pano %s: %s; not swapped, not ledgered", pano_id, smaller)
        print("REFETCH: %s frame_shrank (%s) - not swapped, not ledgered" % (pano_id, smaller))
        return 'frame_shrank'
    if not covers:
        # Google serves this pano larger than the frame we are fetching at - the stored file was stitched
        # at a frame that was never the pano's (e.g. the 13312x6656 the downloader sized non-Seattle panos at
        # until 2022-03; a pano's frame does not change, #217) - so that grid would return the corner of
        # it, at the right dimensions, with no undersized tile and no black. The only gate that can see a
        # silently cropped panorama, and
        # it runs before the fan-out (two requests to reach this answer; a third only for frame_shrank).
        # Permanent: the frame is a property of what Google holds, not of the network.
        return 'frame_grew'

    stitched = gsv.fetch_pano_image(pano_id, width, height, zoom)

    # Three refusals, in the order of how much damage swapping would do. Each leaves the stored bytes exactly
    # as they were; only the code path below all three touches the file.
    if stitched.upscaled:
        # Only a fallback zoom was available for this frame, so the fresh stitch was LANCZOS'd up to reach
        # it. The stored file may well be a genuine zoom-5 stitch, and nothing in the image can tell us -
        # both are at the reported dims. Swapping risks trading full resolution for a 4x upscale, to recover
        # a band worth a fraction of that. Never worth it.
        return 'upscaled'
    if stitched.undersized_tiles:
        # Some request parameter is costing resolution again (#73's tripwire). Whatever came back is no
        # better than what is on disk, and swapping would spend a JPEG generation for nothing.
        return 'undersized'
    black = common.black_fraction(stitched.image)
    if black > max_black:
        logging.warning("REFETCH: pano %s: fresh stitch is %.1f%% black (limit %.1f%%); refusing to swap",
                        pano_id, 100 * black, 100 * max_black)
        return 'too_black'

    if recover_truncated:
        return _recover_truncated(storage_path, pano_id, stitched.image, (width, height), zoom, measure,
                                  measurements, stored_luma, stored_stat)

    recovery = None
    if measure:
        # Measured before the swap, because the comparison needs the bytes the swap is about to replace;
        # recorded after it, for the reason the docstring gives.
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = None       # a real pano is past Pillow's decompression-bomb ceiling
        with Image.open(_stored_path(storage_path, pano_id)) as old_image:
            recovery = measure_recovery(old_image, stitched.image)
        if recovery is not None:
            recovery.update({'pano_id': pano_id, 'zoom': zoom,
                             'width': width, 'height': height,
                             'old_bytes': os.path.getsize(_stored_path(storage_path, pano_id))})

    with atomic_output_path(_stored_path(storage_path, pano_id)) as tmp_path:
        _save_pano(stitched.image, tmp_path)
    _refresh_display_copy(storage_path, pano_id, stitched.image)
    if recovery is not None:
        measurements.append(recovery)
    return 'replaced'


def _check_unchanged(path, stored_stat):
    """Raise RuntimeError (transient) if the file at `path` is no longer the one `stored_stat` described."""
    now = os.stat(path)
    if (now.st_size, now.st_mtime_ns) != (stored_stat.st_size, stored_stat.st_mtime_ns):
        raise RuntimeError('stored file %s changed while it was being fetched' % (path,))


def _recover_truncated(storage_path, pano_id, image, recorded_dims, zoom, measure, measurements, stored_luma,
                       stored_stat):
    """The match gate, then the swap: `recovered` or `mismatch` (#274).

    Runs after every older refusal and before any write. On a mismatch the stored bytes and the display copy
    are untouched, and the numbers go to both channels: `mismatch` cannot tell a Google re-render from a
    stored file the 2022 code resized from a zoom-3 grid, a stored tile left black, or encoder drift, and the
    band MAE and the worst tile are what separate them. With `measure`, a record is appended for both outcomes
    - for `recovered` only after the swap lands, as in refetch_pano. `stored_luma` is the stored file's luma
    (uint8), decoded by refetch_pano before the fetch, and `stored_stat` its os.stat from then: a file that
    changed during the fetch (size or mtime) is a transient RuntimeError, checked before the gate judges and
    again just before the swap, so neither the verdict nor the swap rests on a stale decode (#275 review 2).
    """
    import numpy as np
    path = _stored_path(storage_path, pano_id)
    stored_dims = jpeg_dimensions(path)
    geometry = TRUNCATED_FRAMES.get((stored_dims, tuple(recorded_dims)))
    if geometry is None:
        # The stored file changed between the decision and the fetch. Transient: re-decided next run.
        raise RuntimeError('stored frame %r is no longer the truncated pair for %r' % (stored_dims, recorded_dims))
    _check_unchanged(path, stored_stat)
    result = match_truncated(stored_luma, image, geometry.band_rows, geometry.tile, detail=measure)

    record = None
    if measure:
        below_top, stored_width, stored_height = geometry.band_rows[1], stored_dims[0], stored_dims[1]
        below_mae = None
        if stored_height > below_top:
            below = _recompressed_luma(image, (0, below_top, stored_width, stored_height))
            below_mae = float(_abs_diff(stored_luma[below_top:], below).mean(dtype=np.float64))
        record = {'mode': 'recover_truncated', 'pano_id': pano_id, 'zoom': zoom,
                  'band_mae': result['band_mae'], 'band_mae_raw': result['band_mae_raw'],
                  'worst_tile_mae': result['worst_tile_mae'], 'tile_frac_over_8': result['tile_frac_over_8'],
                  'band_rows_px': list(geometry.band_rows), 'below_band_mae': below_mae,
                  'max_band_mae': MATCH_MAX_BAND_MAE, 'max_tile_mae': MATCH_MAX_TILE_MAE,
                  'stored_dims': list(stored_dims), 'recorded_dims': list(recorded_dims),
                  'old_bytes': stored_stat.st_size, 'stored_mtime': stored_stat.st_mtime}

    if not result['match']:
        message = ("pano %s: mismatch - band MAE %.4f (limit %g), worst tile MAE %.4f (limit %g); the fresh "
                   "stitch is not the stored file's picture, so the stored file is kept"
                   % (pano_id, result['band_mae'], MATCH_MAX_BAND_MAE, result['worst_tile_mae'],
                      MATCH_MAX_TILE_MAE))
        logging.warning("REFETCH: %s", message)
        print("REFETCH: %s" % (message,))
        if record is not None:
            record['outcome'] = 'mismatch'
            measurements.append(record)
        return 'mismatch'

    _check_unchanged(path, stored_stat)
    with atomic_output_path(path) as tmp_path:
        _save_pano(image, tmp_path)
    _refresh_display_copy(storage_path, pano_id, image)
    if record is not None:
        record['outcome'] = 'recovered'
        measurements.append(record)
    return 'recovered'


def refetch_store(storage_path, records, dry_run=False, fixed_after=None, allow_dims_change=False,
                  max_black=MAX_BLACK_FRACTION, measure=False, sample=None,
                  max_runtime_minutes=None, max_panos=None, min_pano_interval=0.0, recover_truncated=False):
    """Work through `records`, repairing what needs it. Returns a Counter of outcomes.

    Candidates are shuffled, for the reason the depth phase shuffles (gsv.download_depth_maps): a transient
    failure leaves no ledger row, so a stable order re-attempts the same failing head block every run - and
    with the consecutive-failure breaker below, five persistently failing panoramas at the head of a stable
    list would stop every run before it reached any new work. That deliberately discards whatever order a
    work-list was written in; --sample needs a random draw anyway, and a budget-cut pass therefore did a
    random slice of the work rather than a prioritised one.

    @return Counter with one key per outcome, plus 'transient_failures' and (when a budget cut the run short)
            'stop_reason' - whose value is a STRING, not a count, so `sum(counts.values())` is not safe on
            this return value. Read outcomes by key. reports/scripts/refetch_pilot.py sums the ledger file
            instead, which carries outcomes only.
    """
    if fixed_after is None:
        fixed_after = _parse_fixed_after(DEFAULT_FIXED_AFTER)

    ledger_path = os.path.join(storage_path, LEDGER_FILENAME)
    measurements_path = os.path.join(storage_path, TRUNCATED_MEASUREMENTS_FILENAME if recover_truncated
                                     else MEASUREMENTS_FILENAME)
    ledgered = load_ledger_statuses(ledger_path)
    candidates = [r for r in records if not blocks(ledgered.get(r['pano_id']), recover_truncated)]
    counts = Counter({'skipped_ledgered': len(records) - len(candidates)})

    random.shuffle(candidates)
    if sample is not None:
        candidates = candidates[:sample]

    measurements = []
    run_start = time.monotonic()
    fetched = consecutive_failures = consecutive_undersized = 0
    last_fetch_at = None
    stop_reason = None
    would_fetch_mtimes = []

    ledger_file = None
    ledger = None
    if not dry_run:
        ledger_existed = os.path.isfile(ledger_path)
        ledger_file = open(ledger_path, 'a', newline='')
        # lineterminator='\n' and the group-writable mode, for the reasons the image ledger gives: other lab
        # users' runs append to the same store, and a mixed line ending hands ops a trailing '\r' to grep.
        ledger = csv.writer(ledger_file, lineterminator='\n')
        if not ledger_existed:
            ledger.writerow(['pano_id', 'status'])
            ledger_file.flush()
            try:
                os.chmod(ledger_path, 0o664)
            except OSError:
                pass    # lost the race to another user's run; their file, their modes

    try:
        for record in candidates:
            pano_id = record['pano_id']
            outcome, fetch_dims = decide_without_fetching(storage_path, record, fixed_after,
                                                          allow_dims_change, recover_truncated)

            if outcome is None:
                if dry_run:
                    # The point of --dry-run is the shape of the work: how many panoramas a real run would
                    # actually fetch, without asking Google anything.
                    counts['would_fetch'] += 1
                    if recover_truncated:
                        would_fetch_mtimes.append(os.path.getmtime(_stored_path(storage_path, pano_id)))
                    continue
                if max_runtime_minutes is not None:
                    # time.monotonic, never the wall clock: an NTP step must not stretch the budget (#51).
                    elapsed = (time.monotonic() - run_start) / 60.0
                    if elapsed >= max_runtime_minutes:
                        stop_reason = 'max-runtime'
                        print("REFETCH: max runtime of %.1f minutes reached (%.1f elapsed). Stopping."
                              % (max_runtime_minutes, elapsed))
                        break
                if max_panos is not None and fetched >= max_panos:
                    stop_reason = 'max-panos'
                    print("REFETCH: max panos (%d) reached. Stopping." % (max_panos,))
                    break
                if min_pano_interval and last_fetch_at is not None:
                    remaining = min_pano_interval - (time.monotonic() - last_fetch_at)
                    if remaining > 0:
                        time.sleep(remaining)
                last_fetch_at = time.monotonic()
                fetched += 1
                try:
                    outcome = refetch_pano(storage_path, record, fetch_dims, max_black, measure,
                                           measurements, recover_truncated)
                    consecutive_failures = 0
                    if measurements:
                        # As each swap lands, not at the end of the run: --measure is the mode that doubles
                        # peak memory, so an OOM kill is the likeliest way this run dies, and a record held
                        # until `finally` would die with it.
                        _append_measurements(measurements_path, measurements)
                        measurements.clear()
                except Exception as e:
                    # Transient by construction: everything permanent is a returned outcome. Counted but NOT
                    # ledgered, so it retries next run - the #41 semantics both nightly ledgers use.
                    counts['transient_failures'] += 1
                    consecutive_failures += 1
                    logging.error("REFETCH: pano %s failed: %s", pano_id, str(e))
                    print("REFETCH: %s failed (%s)" % (pano_id, e))
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        stop_reason = 'consecutive-failures'
                        print("REFETCH: %d consecutive failures. Stopping rather than spending the rest of "
                              "the budget on a wall." % (consecutive_failures,))
                        break
                    continue

            counts[outcome] += 1
            # A reopened id (RECOVER_REOPENS) that gets the same verdict again is not re-written, so a re-run
            # of the mode does not grow the ledger.
            if ledger is not None and outcome in LEDGERED_OUTCOMES and \
                    outcome not in ledgered.get(pano_id, ()):
                ledger.writerow([pano_id, outcome])
                ledger_file.flush()
            if outcome in ('replaced', 'recovered'):
                print("REFETCH: %s %s" % (pano_id, outcome))
                logging.info("REFETCH: pano %s %s at %dx%d", pano_id, outcome, *fetch_dims)
            if outcome in FAN_OUT_OUTCOMES:
                consecutive_undersized = consecutive_undersized + 1 if outcome == 'undersized' else 0
            if outcome == 'undersized':
                # Both channels, as the depth phase does: stdout is how someone hears about it tonight, the
                # log is what is still there next week.
                logging.error("REFETCH: pano %s: tiles came back undersized; the CBK request is costing "
                              "resolution again (#73). Not swapped, not ledgered.", pano_id)
                print("REFETCH: %s came back undersized - not swapped, not ledgered" % (pano_id,))
                if consecutive_undersized >= MAX_CONSECUTIVE_UNDERSIZED:
                    stop_reason = 'undersized'
                    print("REFETCH: %d consecutive undersized fetches. The CBK request is costing resolution "
                          "again (#73); check its parameters before re-running. Stopping."
                          % (consecutive_undersized,))
                    break
    finally:
        if ledger_file is not None:
            ledger_file.close()
        if measurements:
            _append_measurements(measurements_path, measurements)

    if would_fetch_mtimes:
        _print_mtime_summary(would_fetch_mtimes)
    if stop_reason:
        counts['stop_reason'] = stop_reason
    return counts


def _print_mtime_summary(mtimes):
    """--recover-truncated --dry-run: when the candidates' stored files were written (decision D3 on #274).

    Every truncated file should predate the #74/#181 frame checks reaching the scraper box; one written after
    means a writer path those checks do not cover, and the full run should wait until it is understood. There
    is no mtime gate - a person reads this against the deploy date before the run. Local time, as
    --fixed-after is.
    """
    day = lambda stamp: time.strftime('%Y-%m-%d', time.localtime(stamp))
    print("Stored mtimes of the %d candidate(s): %s to %s. Per month:"
          % (len(mtimes), day(min(mtimes)), day(max(mtimes))))
    for month, n in sorted(Counter(day(m)[:7] for m in mtimes).items()):
        print("  %s  %d" % (month, n))


def _append_measurements(path, measurements):
    """One JSON object per line, appended. A pilot's raw data - reduced into a report by a study script, not
    here."""
    with open(path, 'a', encoding='utf8') as f:
        for record in measurements:
            f.write(json.dumps(record, allow_nan=False) + '\n')


def _print_summary(counts):
    print("\nOutcomes:")
    for key in OUTCOMES:
        if counts.get(key):
            print("  %-14s %d" % (key, counts[key]))
    for key in ('would_fetch', 'skipped_ledgered', 'transient_failures'):
        if counts.get(key):
            print("  %-14s %d" % (key, counts[key]))
    if counts.get('stop_reason'):
        print("  stopped early: %s" % (counts['stop_reason'],))
    if counts.get('transient_failures'):
        print("Transient failures are not ledgered and retry on the next run; no panorama was lost.")
    if counts.get('undersized'):
        print("Undersized fetches are not ledgered: check the CBK request parameters (#73) before re-running.")


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)

    if not os.path.isdir(args.storage_path):
        raise SystemExit("No such store: %s" % (args.storage_path,))

    # A dry run promises to write nothing to the store, and that includes its log file.
    configure_logging(None if args.dry_run else os.path.join(args.storage_path, LOG_FILENAME))
    # A stop must run the finally that closes the ledger and flushes the measurements, rather than discarding
    # them - DownloadRunner translates SIGTERM for the same reason.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    if args.recover_truncated:
        # The gate decodes a stored 13312x6656 file (89 MP), at the edge of Pillow's default ceiling.
        common.raise_decompression_bomb_ceiling()
    try:
        records = (walk_store(args.storage_path) if args.from_store
                   else read_worklist(args.worklist, city=args.worklist_city))
    except ValueError as e:
        # A work-list the reader refuses (no pano_id column, both dims spellings, a --worklist-city typo) is
        # a usage error: argparse's exit 2 and one line, not a traceback.
        parser.error(str(e))
    print("Considering %d panorama(s) from %s"
          % (len(records), 'the store' if args.from_store else args.worklist))

    counts = refetch_store(args.storage_path, records, dry_run=args.dry_run, fixed_after=args.fixed_after,
                           allow_dims_change=args.allow_dims_change, max_black=args.max_black,
                           measure=args.measure, sample=args.sample,
                           max_runtime_minutes=args.max_runtime, max_panos=args.max_panos,
                           min_pano_interval=args.min_pano_interval,
                           recover_truncated=args.recover_truncated)
    _print_summary(counts)

    # Exit 1 on transient failures (something is wrong with the network or the store) and on any undersized
    # fetch (the CBK request is costing resolution again, #73) - both are things cron should say. Every other
    # outcome, `gone` included, is this tool working correctly.
    return 1 if counts.get('transient_failures') or counts.get('undersized') else 0


if __name__ == '__main__':
    raise SystemExit(main())
