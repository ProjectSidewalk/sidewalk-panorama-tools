# !/usr/bin/python3

import argparse
import collections
import csv
import json
import logging
import math
import os
import random
import signal
import sys
import time
from datetime import datetime
from os.path import exists

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from downloaders import DownloadResult, download_pano, gsv, mapillary, store_sftp
from downloaders import common
from downloaders.common import raise_decompression_bomb_ceiling
from downloaders.common import note_condition


def _reservation_minutes(value):
    """argparse type= for --min-depth-runtime: a finite, non-negative float.

    Without this, a negative value or nan silently made no reservation and inf silently zeroed the image
    phase — a misconfiguration should fail the run at parse time, not misbehave quietly for months.
    """
    try:
        minutes = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("invalid float value: %r" % (value,))
    if math.isnan(minutes) or math.isinf(minutes) or minutes < 0:
        raise argparse.ArgumentTypeError("must be a finite, non-negative number of minutes: %r" % (value,))
    return minutes


# The stop reason that means "a budget stopped this phase; more time would have kept it going". It is the
# same string downloaders.gsv writes for the depth phase (DEPTH_STOP_MAX_RUNTIME) and the same one
# scrape_queue compares against to decide who gets an extra pass (#43), so all three are pinned to each
# other by tests: a rename in one alone would silently turn every city into "finished" and leave the
# night's leftover window unspent.
STOP_MAX_RUNTIME = 'max-runtime'

# Run conditions (#161): shapes this runner calls a failure of the night without changing its own exit code.
# Each is noted into the run summary's `conditions` list (downloaders.common.note_condition) and scrape_queue
# books it against the night, which is what makes cron_notify --only-on-failure deliver it. The depth phase's
# five are gsv.DEPTH_CONDITIONS; scrape_queue.CONDITION_LABELS repeats the whole vocabulary and a test pins it.
CONDITION_MAPILLARY_TOKEN = 'mapillary-token-missing'
CONDITION_UNSUPPORTED_SOURCE = 'unsupported-source'
CONDITION_PANO_LIST_EMPTY = 'pano-list-empty'
# Ids dropped at intake (common.PANO_ID_SHAPE). No floor: production had none on 2026-11-23, so one is a probe
# of the store's paths or a new id form, and the second would otherwise be skipped every night in silence.
CONDITION_PANO_ID_UNSAFE = 'pano-id-unsafe'
CONDITION_IMAGES_NO_SUCCESS = 'images-no-success'
CONDITION_PANO_SCHEMA_DRIFT = 'pano-schema-drift'
# One or more panos refused with gsv.FrameDisagreementError (#185 Part 1). No floor: 0 of 651 live labelled
# panos disagreed in the 2026-08-09 census, so one refusal is news (Jon, 2026-10-06, Q2). The count also goes
# into the run summary as `frame_refusals`, and deliberately not into log.csv (Q1; #182 owns any widening).
CONDITION_FRAME_DISAGREEMENT = 'frame-disagreement'
# One or more GSV stitches were SAVED with an exact-black band deeper than common.EDGE_BAND_MAX_FRACTION along
# the bottom or right edge (#179): ledgered downloaded=1, so a pano fires this once, the night it is
# downloaded. Its own code, not an exclusion from a frame-disagreement count (#213 review, S2): a band is not
# a frame disagreement, the limit is uncalibrated, and the detail names the first pano for the morning.
CONDITION_EDGE_BAND = 'edge-band'
# pano_id_log.csv could not be read, or csv could not parse it (a field over csv.field_size_limit(): a crash that
# wrote binary junk), so the image phase - or the store pull - sat the run out without attempting a pano (#203).
# The twin of gsv.DEPTH_CONDITION_LEDGER (#189), and its own code because the remedy is a different file. Nothing
# repairs the ledger for us (it is store state), so this recurs every night until someone does (docs/ops.md).
CONDITION_IMAGE_LEDGER = 'image-ledger-unusable'
# A .jpg an image phase found on disk without a ledger row - one this run did not write - is not a whole JPEG
# (#239): common.stored_jpeg_verdict refused it on the cheap check AND on a full decode. It is NOT ledgered and
# NOT touched - the store is an archive, so the runner never moves or deletes a stored file on its own
# judgement - and it is counted in field 9 (failed). Nothing refetches it (the file is still the resume
# marker), so it recurs every run until an operator acts: verify_store.py --quarantine, or a hand-appended `1`
# row for a file checked by eye (docs/ops.md, "A stored file that is not a whole JPEG").
CONDITION_INCOMPLETE_ON_DISK = 'incomplete-on-disk'
# One or more GSV panos Google serves LARGER than the app's frame were kept at Google's frame as <pano_id>.native
# beside an app-frame copy (#185 Part 2; only while gsv.KEEP_SERVED_LARGER_ORIGINALS is on, and it ships off), or
# had that copy rebuilt from an original on disk. CONDITION_EDGE_BAND's model: counted on gsv._served_larger_run,
# reported once at the end of the image phase with the first pano in the detail. A condition although the pano
# succeeded, because the app's record is wrong and, with the switch on, no frame disagreement says so any more.
CONDITION_SERVED_LARGER_KEPT = 'served-larger-kept'
RUN_CONDITIONS = gsv.DEPTH_CONDITIONS | frozenset({
    CONDITION_MAPILLARY_TOKEN, CONDITION_UNSUPPORTED_SOURCE, CONDITION_PANO_LIST_EMPTY, CONDITION_PANO_ID_UNSAFE,
    CONDITION_IMAGES_NO_SUCCESS, CONDITION_PANO_SCHEMA_DRIFT, CONDITION_FRAME_DISAGREEMENT,
    CONDITION_EDGE_BAND, CONDITION_IMAGE_LEDGER, CONDITION_INCOMPLETE_ON_DISK, CONDITION_SERVED_LARGER_KEPT})

# What makes the image ledger unusable rather than one row bad (#203): gsv.DEPTH_LEDGER_UNUSABLE_ERRORS' twin, for
# the same reasons. OSError: it could not be read. csv.Error: a field over csv.field_size_limit(), the one damage
# class progress_check still raises on. UnicodeDecodeError is kept although progress_check replaces bad bytes and
# so never raises it: dropping the errors= kwarg can then never reintroduce the crash, only the cost of one bad byte.
IMAGE_LEDGER_UNUSABLE_ERRORS = (OSError, csv.Error, UnicodeDecodeError)

# `images-no-success` needs at least this many raised attempts and not one answer - or a budget stop with
# nothing but raises behind it (see download_panorama_images). A floor, because one or two transient
# failures on a mature city whose only candidates are perennial raisers is an ordinary night; ten raises and
# nothing else is a run that could not download anything. `raised` and `answered` are this run's attempts
# only: fail_count is seeded from the ledger's downloaded=0 rows, so seattle's Final result line reads
# "0 success ... 14603 failed" on a night it attempted nothing (fields 7-11 `0,0,14603,169325,183928`
# against 183,927 served, 2026-09), and keying on it would alarm every mature city nightly.
# Measured for the #174 review: richmond-va 1 raise and bayonne-fr 0 in their current scrape.logs.
# TODO(#161): the GSV fleet is not yet measured - GSV perennial raisers (a stitch persistently >50% black
# raises every night) are the likelier population; `grep -c "IMAGEDOWNLOAD: Failed to download pano"
# /mnt/panostore/*/scrape.log` on the box closes it - together with each raise's duration, which since #178
# step 1 (from the deploy of #229) is the `(after S s)` suffix on that same scrape.log ERROR line (the
# `--- N seconds ---` line is a print and never reached the file), and which sizes
# IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS below (#174 final review). Lines written before that deploy carry no
# suffix, so a suffix-less raise line from before it is NOT a frame disagreement.
IMAGE_NO_SUCCESS_MIN_RAISED = 10

# The budget arm of `images-no-success` also needs the raises to have taken at least this long ON AVERAGE
# (#174 final review). The arm exists for a blackholed network, where each pano's first request rides
# _request_session's five retries at a 30 s timeout - ~3.5 minutes per raise - so the budget goes after two or
# three. Without a duration gate it fired after ONE raise of any length, so a mature city whose few perennial
# raisers each spend most of a minute in tile retries, and fill the 6-minute image share between them, would
# alarm every night: fewer than ten raises, and a max-runtime stop. 60 s is under a third of the blackhole's
# cost and above what the review expects of a slow single pano; it is the reviewer's figure, not a
# measurement, and the mean is written into the condition's detail on both arms so the floor measurement
# (the TODO above) can read it off the queue's summary line.
IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS = 60.0

# The keys every /adminapi/panos record must carry, and the fraction of records lacking one that makes the
# list a schema drift rather than a few odd rows (D8, #161). A missing KEY counts and a blank VALUE (None)
# does not. `pano_id` is belt-and-braces: _normalize_pano_records has already dropped every record without one
# (D9). A renamed `source` would drop every pano as unsupported, which is why it stops the run.
INTAKE_REQUIRED_KEYS = ('pano_id', 'source')
INTAKE_SCHEMA_MIN_FRACTION = 0.9

# The frame keys, which since #184 are REPORTED at the same fraction and no longer stop the run. D8 shipped
# with them in INTAKE_REQUIRED_KEYS because a missing width/height made download_single_pano a PERMANENT
# downloaded=0 at zero requests, so a renamed field would have written off every new GSV pano in a night. Now
# a dimensionless GSV pano takes its frame from photometa, one request, and nothing is written off without
# asking Google. Over /adminapi/panos a null and a rename are ONE shape - Play's writeNullable omits the key for
# a null (seattle served 106 of 183,927 records that way, 2026-09), and only the -c intake produces a blank
# value - and a whole city can be dimensionless at the source: washington-dc served 78,300 of 78,301 records
# without dims (2026-10-06, SidewalkWebpage#5667), so a stop here kept DC from being scraped at all and failed
# every night. The fraction cannot tell DC from a rename; what a rename now costs is one photometa request
# per new GSV pano and #74's app-vs-Google frame check, not the panos, and that is what the report says.
INTAKE_FRAME_KEYS = ('width', 'height')


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument('d', help='sidewalk_server_domain - FQDN of SidewalkWebpage server to fetch pano list from, i.e. sidewalk-columbus.cs.washington.edu')
    parser.add_argument('s', help='storage_path - location to store scraped panos')
    parser.add_argument('-c', nargs='?', default=None, help='csv_path - location of csv from which to read pano metadata')
    parser.add_argument('--all-panos', action='store_true', help='Download images for all panos that users visited, even if no labels were added on them. Does not affect depth, which always covers every pano.')
    parser.add_argument('--skip-depth', action='store_true', help='Skip downloading GSV depth maps (downloaded by default via the streetlevel library).')
    parser.add_argument('--max-runtime', type=float, default=None, metavar='MINUTES', help='Stop starting new downloads after this many minutes have elapsed.')
    parser.add_argument('--min-depth-runtime', type=_reservation_minutes, default=0.0, metavar='MINUTES', help='Reserve the last MINUTES of --max-runtime for the depth phase when the depth ledger shows unresolved work, so an image backlog cannot starve depth. This is a reservation carved out of the image phase\'s start budget, not a hard floor on depth wall time: the image phase stops STARTING new panos once its share is spent (a pano already in flight can overrun into the reserved slice), and depth still ends at --max-runtime, so it also gets any slack images leave. If the reservation meets or exceeds --max-runtime, NO images are downloaded that run. Default 0 (no reservation); it is a share of --max-runtime, and the production queue passes 6 of a 12-minute slot. Ignored without --max-runtime or with --skip-depth.')
    parser.add_argument('--max-depth-requests', type=int, default=None, metavar='N', help='Stop the depth phase after this many depth metadata requests.')
    parser.add_argument('--depth-block-latch', default=None, metavar='PATH', help='Where to remember that Google refused this host, so the next city in the queue stands down instead of rediscovering the block with fresh requests. Defaults to a file in the system temp directory - LOCAL disk, not the pano store, because it is a fact about this host and because the storage dir given to a run belongs to a single city. A latch younger than 6 hours skips the depth phase entirely, and the GSV image phase stops asking photometa (every zoom then comes from the tile probe); images still download. The image phase reads and writes this same file, so a photometa refusal there, or 3 consecutive refused GSV panos (1 while a latch is fresh), also stands the depth phase down.')
    parser.add_argument('--depth-pace-state', default=None, metavar='PATH', help='Where the depth pacer remembers the request interval this host has EARNED, so the next city in the queue opens there instead of ramping down from depth_start_interval again. Only earned speed is remembered - a back-off or a refusal (in either phase) resets it - and a file older than a day is ignored. Defaults to a file in the system temp directory beside the block latch, for the same reasons.')
    parser.add_argument('--width-alarm-latch', default=None, metavar='PATH', help='Where to remember that this host has already alarmed on a frame wider than the viewer ceiling (#121). The FIRST run that sees one exits 1, so the failure-only alarm wrapper delivers it; later runs find this file and only warn. Delete it to re-arm. Defaults to a file in the system temp directory - local disk, because a wider frame is a fact about Google, not one city.')
    parser.add_argument('--run-summary-file', default=None, metavar='PATH', help='Write a small JSON object naming what stopped each phase (image_stop, depth_stop) to PATH. This is how scrape_queue decides which cities still have work and so get an extra pass over the leftover window (#43); nothing else reads it, and without the flag nothing is written. Deliberately has no default: a default path would write into whatever CWD cron happened to start in.')
    # Store mode (#30). The help text says the two operator facts in so many words, and a test pins them.
    parser.add_argument('--from-store', type=store_sftp.remote_city_id, default=None, metavar='CITY_ID', help='Pull already-scraped panoramas for this city from the Project Sidewalk pano store over SFTP instead of downloading them from the imagery provider. The default, without this flag, is to download from the provider yourself. This mode is for collaborators with a working relationship with the Project Sidewalk team, who issue the SFTP credentials it needs; read them from PS_SFTP_HOST / PS_SFTP_BASE (and optionally PS_SFTP_USER / PS_SFTP_PORT / PS_SFTP_KEY) or the matching --sftp-* flags. CITY_ID is the city folder on the store (e.g. seattle-wa) and has no default. Google is never contacted in this mode: the depth phase is skipped unless --with-depth pulls the stored artifacts instead. A pano the store does not have yet is retried next run, never written off.')
    parser.add_argument('--with-depth', action='store_true', help='With --from-store: also pull the stored .depth.npz for every GSV pano that lacks one locally. Writes nothing to depth_log.csv.')
    parser.add_argument('--sftp-host', default=None, help='With --from-store: the pano store host (default: $PS_SFTP_HOST).')
    parser.add_argument('--sftp-base', default=None, help='With --from-store: the pano store root on that host (default: $PS_SFTP_BASE).')
    parser.add_argument('--sftp-user', default=None, help='With --from-store: SSH user (default: $PS_SFTP_USER, else ~/.ssh/config).')
    parser.add_argument('--sftp-port', default=None, help='With --from-store: SSH port (default: $PS_SFTP_PORT, else ~/.ssh/config).')
    parser.add_argument('--sftp-key', default=None, help='With --from-store: SSH private key (default: $PS_SFTP_KEY, else ~/.ssh/config).')
    # Deprecated no-op, kept for one release so existing invocations don't crash argparse.
    parser.add_argument('--attempt-depth', action='store_true', help=argparse.SUPPRESS)
    return parser


def configure_logging(log_path):
    """Set up run-wide logging to log_path (scrape.log on the pano store).

    Rotation (10 MB x 3) bounds growth now that the file persists across runs instead of dying with the
    container; each DEBUG record is a synchronous write over sshfs, which is also why urllib3's per-request
    chatter is capped at WARNING. If the log file itself can't be opened, fall back to stderr with one loud
    warning rather than killing the scrape: the log is evidence, not cargo.

    mapillary.TokenRedactionFilter is added to the HANDLER, not the root logger: a Logger's own filters run
    only for records it originates itself, while a Handler's filters run for every record that reaches it
    regardless of which logger (root, 'urllib3', anything a future dependency adds) produced it. This is the
    one handler every record in the process funnels through, so it's the only place a filter added here is
    guaranteed to see a leak no matter which module's message carries it (2026-09 PR #100 review, finding 2).
    """
    try:
        handler = common.GroupWritableRotatingFileHandler(log_path, maxBytes=10 * 1024 * 1024, backupCount=3)
        fallback_error = None
    except OSError as e:
        handler = logging.StreamHandler()
        fallback_error = e
    handler.setFormatter(logging.Formatter(logging.BASIC_FORMAT))
    handler.addFilter(mapillary.TokenRedactionFilter())
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    if fallback_error is not None:
        logging.warning("Could not open %s (%s); logging to stderr for this run", log_path, fallback_error)
    logging.getLogger('urllib3').setLevel(logging.WARNING)


def progress_check(csv_pano_log_path):
    """Read the image ledger once: every ledgered pano id, plus the prior counters seeded into this run's.

    A row means "resolved": downloaded == 1 counts as a prior success (skipped this run), 0 as a permanent
    failure (the source has nothing for this pano); either way the pano is never re-attempted. Transient
    failures are not ledgered at all (#41), so they are absent here and retry next run.

    Row-tolerant on the gsv._load_depth_log model: a line torn by a crash mid-append (or a float minted by
    the old rewrite path) is skipped, so a damaged ledger degrades to re-attempting a few panos instead of a
    ParserError that crashes every future run (#55). Reads with csv, not pandas, so the id type can never
    depend on what the ids happen to look like (#46).

    TWO widths are legal, and this is the one place that knows it. Rows were `pano_id,downloaded` until
    2026-09-10 and are `pano_id,downloaded,fetched_at` after it (#114), so every long-lived store holds
    both: the header and the first million rows are two fields, everything appended since is three. Nothing
    rewrites the old rows - see docs/ops.md - so tolerating the mixture here is not a migration step, it is
    the permanent state.

    Written as a membership test rather than `len(row) >= 2` deliberately. The looser form would accept a
    four-field row, and a row with a surplus field is the signature of a torn append or a stray comma, which
    is exactly the damage the tolerance above exists to survive rather than to trust. Widening this to a new
    width is a decision, not a default.

    The `!= 2` this replaced was load-bearing in the dangerous direction: it silently `continue`d on every
    three-field row, so a timestamped ledger parsed as EMPTY. Nothing raises - the whole corpus reads as
    unattempted, permanent `downloaded=0` verdicts stop being terminal and are re-requested against Google
    every night, duplicate rows accumulate, and the prior-failure counters that seed log.csv's column 9 all
    read zero. That is the shape of a rollback to a pre-#114 build, and it is why the writer and this reader
    ship in the same commit.

    The depth and refetch ledgers keep their own `!= 2`: neither gained a column, and a shared helper here
    would let a future widening of one silently widen all three.

    Five kinds of damage, two costs - gsv._load_depth_log's list, which this reader mirrors (#189, #203):
    - A malformed row (a line torn by a crash mid-append) is skipped, above, so that pano is re-attempted.
    - A stray '"' is a literal character, because the ledger is read with QUOTE_NONE: the writer never quotes
      (ids are common.PANO_ID_SHAPE; fetched_at is digits and ' ', '-', ':', '.', '+' - never a quote or a comma), so
      nothing legitimate changes. Under csv's default quoting it opened a field that swallowed every later row,
      future appends included, and the read returned a partial set with no error - every pano after the quote
      read as unattempted, and its permanent downloaded=0 verdict went back to the provider every night - until
      that tail outgrew the field-size limit and became the last item.
    - A byte that is not UTF-8 is replaced, not raised (the platform default encoding raised UnicodeDecodeError
      and ended the night): the replacement lands inside one field, so that row either fails the shape check or
      carries an id that matches no pano. Either way that one pano is re-attempted; nothing is written off.
    - A NUL byte - the zero-filled residue a crash most often leaves - is stripped before csv sees it, so it too
      costs at most its own row. Python 3.10 raises `line contains NUL` rather than parse such a line; 3.11
      accepts it. Stripping makes every version agree.
    - A field longer than csv.field_size_limit() raises csv.Error, deliberately. The callers
      (IMAGE_LEDGER_UNUSABLE_ERRORS, in _read_image_ledger) sit the phase out under `image-ledger-unusable`.
      Returning the rows before the bad line instead would re-request every pano after it - the permanent
      downloaded=0 verdicts included - against the providers, every night until the file is repaired.

    @raises csv.Error on an over-long field; OSError if the file cannot be read.
    """
    ledgered_ids, total_processed, total_success = set(), 0, 0
    with open(csv_pano_log_path, newline='', encoding='utf-8', errors='replace') as f:
        for row in csv.reader((line.replace('\0', '') for line in f), quoting=csv.QUOTE_NONE):
            if len(row) not in (2, 3) or row[0] == 'pano_id' or row[1] not in ('0', '1'):
                continue
            ledgered_ids.add(row[0])
            total_processed += 1
            total_success += row[1] == '1'
    return ledgered_ids, total_processed, total_success, total_processed - total_success


# A module attribute so a test can widen it to reach the defences behind it.
_PANO_ID_SHAPE = common.PANO_ID_SHAPE


def _normalize_pano_records(records, conditions=None):
    """Coerce pano_id to str at the intake boundary, drop empty/'tutorial'/unsafe rows, dedupe keeping the first.

    Numeric (Mapillary) ids otherwise arrive as ints and crash every pano_id[:2] shard slice, and set
    membership against the ledger's string ids silently misses (#46). Centralised so the CSV and webserver
    paths cannot drift - the CSV path also gains the tutorial/empty filter the webserver path always had.
    """
    unique_ids = set()
    kept = []
    unsafe = []
    for record in records:
        raw = record.get('pano_id')
        # The float-nan case is the JSON path, not the CSV one: Python's json parses a bare NaN literal by
        # default, so response.json() can hand us one, and str() would keep it as the id 'nan' - a real
        # shard path, na/nan.jpg. (It used to be the CSV path too: pd.read_csv returned nan for a blank
        # cell even under dtype={'pano_id': str}. csv.DictReader returns '', which falls through to the
        # empty check below.)
        if raw is None or (isinstance(raw, float) and math.isnan(raw)):
            pano_id = ''
        else:
            pano_id = str(raw)
        if pano_id in unique_ids:
            continue
        if not pano_id or pano_id == 'tutorial':
            print("Pano ID is an empty string or is for tutorial")
            continue
        if not _PANO_ID_SHAPE.fullmatch(pano_id):
            unique_ids.add(pano_id)
            unsafe.append(pano_id)
            continue
        record['pano_id'] = pano_id
        unique_ids.add(pano_id)
        kept.append(record)
    if unsafe:
        # Both channels (CLAUDE.md), clipped: the ids are whatever a stranger typed.
        detail = ("%d pano id(s) that are not a provider id (letters, digits, '_', '-', then optional '.' "
                  "padding); first: %s" % (len(unsafe), ', '.join('%.80r' % pano_id for pano_id in unsafe[:3])))
        message = "WARNING - dropped %s. Never fetched, never ledgered." % detail
        logging.warning(message)
        print(message)
        # stdout reaches the night's message only on a night that already fails, so this fails it (#161).
        note_condition(conditions, CONDITION_PANO_ID_UNSAFE, detail)
    return kept


# has_labels spellings a hand-made CSV may reasonably use. Everything else raises, because
# select_image_panos tests the value for truth and every non-empty string is true - so an unrecognised
# spelling would silently mean 'labelled' and quietly undo the --all-panos split.
_TRUE_SPELLINGS = frozenset(('true', 't', 'yes', 'y', '1'))
_FALSE_SPELLINGS = frozenset(('false', 'f', 'no', 'n', '0'))


def _parse_has_labels(raw, metadata_csv_path):
    """Coerce a CSV has_labels cell to a real bool. Blank or absent counts as labelled.

    pd.read_csv typed this column from its contents: bool for True/False, int64 for 1/0, float64 (nan) for
    a blank, and str for anything else - INCLUDING ' True ' with padding. The two str cases were silently
    truthy, so a padded or typo'd cell downloaded the pano and said nothing.
    """
    if raw is None:
        return True
    text = raw.strip().lower()
    if not text:
        return True
    if text in _TRUE_SPELLINGS:
        return True
    if text in _FALSE_SPELLINGS:
        return False
    raise ValueError("%s has an unreadable has_labels value %r; expected one of %s"
                     % (metadata_csv_path, raw,
                        ', '.join(sorted(_TRUE_SPELLINGS | _FALSE_SPELLINGS))))


def fetch_pano_ids_csv(metadata_csv_path, conditions=None):
    """
    Loads pano metadata from a CSV file (downloaded from the server). Dedupes on pano_id.
    Expected to include the same columns as /adminapi/panos, notably `source`.

    Read with csv, not pandas (#72), so no field's type depends on what the values happen to look like -
    the inference that caused #46 and #55. Every cell is a str; the two exceptions below are the fields
    whose consumers need something else.

    utf-8-sig because a hand-made CSV out of Excel carries a BOM, which would otherwise glue itself to the
    first fieldname and fire the column guard on a perfectly good file.
    """
    with open(metadata_csv_path, newline='', encoding='utf-8-sig') as csv_file:
        reader = csv.DictReader(csv_file)
        # Fail loudly on a header typo. -c exists for hand-made CSVs, and _normalize_pano_records would
        # otherwise read every row's missing id as blank and filter the whole file out - a run that
        # downloads nothing, prints one 'empty string or tutorial' line per row, and exits 0. fieldnames is
        # None for an empty file, and `'pano_id' not in None` is a TypeError, so check that first.
        if not reader.fieldnames or 'pano_id' not in reader.fieldnames:
            raise ValueError("%s has no 'pano_id' column; found %r"
                             % (metadata_csv_path, reader.fieldnames))
        records = [_normalize_csv_row(row, metadata_csv_path) for row in reader]
    return _normalize_pano_records(records, conditions)


def _normalize_csv_row(row, metadata_csv_path):
    """One DictReader row as the rest of the pipeline expects it.

    Blank cells become None because that is what the consumers test for: gsv.download_single_pano reads the
    dims as `int(v) if v is not None else None`, and a '' walks past that guard into int('').

    Surplus fields are dropped. DictReader files them under the key None; pandas did something far worse
    with the same input - it consumed the first column as the frame's index, so every field shifted by one
    and the real pano_id vanished out of the record entirely, without raising.
    """
    record = {key: (value if value else None) for key, value in row.items() if key is not None}
    if 'has_labels' in record:
        record['has_labels'] = _parse_has_labels(record['has_labels'], metadata_csv_path)
    return record


def fetch_pano_ids_from_webserver(sidewalk_server_fqdn, conditions=None):
    """
    Fetch pano metadata from /adminapi/panos on sidewalk_server_fqdn.

    Each entry is a dict with: pano_id, width, height, lat, lng, camera_heading, camera_pitch, source, has_labels.

    Returns every pano the server knows about. Source-specific dispatch happens at download time, and the
    --all-panos / has_labels split happens in select_image_panos() - the depth phase wants the whole corpus, so
    filtering here would hide unlabelled panos from it.
    """
    # requests with retries and a timeout, like everything else in the repo. The raw http.client this replaced
    # had no timeout (a hung server stalled the nightly run indefinitely), no status check (a 500 or a proxy
    # error page surfaced as an unexplained JSONDecodeError), and never closed the connection (#51).
    with requests.Session() as session:
        # Parity with the http.client path this replaced: no env-proxy routing, no env CA overrides. Session
        # would otherwise newly honour HTTP(S)_PROXY / NO_PROXY / REQUESTS_CA_BUNDLE on the scraper boxes.
        session.trust_env = False
        # read=0: if the read timeout below ever does trip, retrying is just hammering the admin endpoint
        # with the same slow query five more times — fail once instead. Connect failures still retry.
        retry = Retry(total=5, connect=5, read=0, status_forcelist=[429, 500, 502, 503, 504], backoff_factor=1)
        adapter = HTTPAdapter(max_retries=retry)
        # Both schemes, so a redirect hop to http:// can't silently fall back to the retry-less default adapter.
        session.mount('https://', adapter)
        session.mount('http://', adapter)
        # (connect, read) timeouts. The read half is generous because it applies per socket op INCLUDING the
        # wait for the status line, and /adminapi/panos most likely buffers the whole JSON server-side before
        # sending its first byte — on a multi-million-pano city that can take minutes, and it's exactly the
        # fetch this timeout exists to protect.
        response = session.get('https://%s/adminapi/panos' % (sidewalk_server_fqdn), timeout=(30, 600))
        response.raise_for_status()
        jsondata = response.json()

    # The JSON should carry string ids already; normalising here makes that structural (#46).
    return _normalize_pano_records(jsondata, conditions)


def select_image_panos(pano_infos, include_all_panos):
    """
    Narrow the pano list to what the image phase should download.

    --all-panos gates images only: depth is wanted for every pano including ones nobody has labelled, and it costs
    one metadata request per pano either way, so the depth phase always gets the full list.

    A pano with no has_labels key counts as labelled. That preserves the -c path's behaviour for hand-made CSVs,
    which have always downloaded everything in the file regardless of --all-panos.
    """
    if include_all_panos:
        return pano_infos
    return [p for p in pano_infos if p.get('has_labels', True)]


def filter_supported_sources(pano_infos, conditions=None, require_credentials=True):
    """
    Drop panos we can't download in this run, preserving the server's ordering, with a one-time warning per
    reason.

    `conditions`, when given, is the run summary the warnings are also noted into as run conditions (#161):
    a skipped pano is not ledgered, which is right, and was also silent - so richmond-va's 9,229 Mapillary
    panos dropped every night for want of a token would have exited 0.

    Supported sources: gsv, panoramax, and mapillary when MAPILLARY_ACCESS_TOKEN is set. Filtered-out panos
    are NOT written to pano_id_log.csv, so a later run with the token / updated code can still pick them up.

    Order-preserving on purpose (#40): the old implementation regrouped the list by source as a side effect
    of bucketing for the warnings, which put every GSV pano ahead of every Mapillary one - on a city whose
    GSV backlog exceeds --max-runtime, Mapillary then made zero progress, indefinitely and invisibly. A
    filter has no business reordering its input; download_panorama_images shuffles what it actually attempts,
    which is where starvation has to be prevented. The counts below exist only for the warnings.

    @param require_credentials False in store mode (#30): the store already holds the bytes, so a Mapillary
        pano needs no token there - and a collaborator was never meant to have one. Unknown sources are
        still dropped either way: a source this code has never heard of is a signal, not a pull.
    """
    source_counts = {}
    for p in pano_infos:
        source = p.get('source')
        source_counts[source] = source_counts.get(source, 0) + 1

    # Mapillary gets its own warning naming the missing token, so it is never also reported as an
    # unsupported source - hence 'known' rather than reusing 'supported' in the loop below.
    #
    # Panoramax (#110) is in BOTH sets unconditionally: the catalog is keyless, so unlike Mapillary there is
    # no environment variable that can make a city's panos undownloadable and nothing to warn about. Adding
    # the word here is the whole of what stands between Bayonne opening (2026-09-18) and a city whose every
    # pano is silently dropped every night - the run completes, log.csv says it had nothing to do, and
    # CropRunner reports missing_pano for every label (#101's failure shape).
    known = {'gsv', 'mapillary', 'panoramax'}
    supported = {'gsv', 'panoramax'}
    # Both warnings go to stdout AND to scrape.log, the depth phase's pattern (#52 item 6). stdout is what
    # cron mails, which is how an operator finds out tonight; scrape.log is what is still there next week
    # when someone asks why a city's Mapillary panos never arrived. Either channel alone loses one of those.
    if source_counts.get('mapillary'):
        if not require_credentials or mapillary.is_token_set():
            supported.add('mapillary')
        else:
            logging.warning("%d Mapillary panos skipped - set %s to download them",
                            source_counts['mapillary'], mapillary.TOKEN_ENV_VAR)
            print("WARNING: %d Mapillary panos skipped — set %s to download them"
                  % (source_counts['mapillary'], mapillary.TOKEN_ENV_VAR))
            note_condition(conditions, CONDITION_MAPILLARY_TOKEN, '%d Mapillary panos skipped; %s is not set'
                           % (source_counts['mapillary'], mapillary.TOKEN_ENV_VAR))

    unsupported = []
    for source, count in source_counts.items():
        if source not in known:
            logging.warning("%d panos with unsupported source %r skipped", count, source)
            print("WARNING: %d panos with unsupported source %r skipped" % (count, source))
            unsupported.append('%d with source %r' % (count, source))
    if unsupported:
        note_condition(conditions, CONDITION_UNSUPPORTED_SOURCE, 'skipped: ' + ', '.join(unsupported))

    return [p for p in pano_infos if p.get('source') in supported]


class ImageLedger:
    """<storage>/pano_id_log.csv for one phase; see progress_check for what a row means.

    Constructing it reads the prior rows once (ids, prior_total, prior_success, prior_fail). Entering it opens
    the append handle, writing the header when this run creates the file; record() appends one row, flushes
    it and remembers the id. Shared by the image loop and the store pull (#30), so the header, the mode and
    the line terminator have one definition - a third hand-copied block is the one that forgets a clause.

    One handle held for the whole phase, appended and flushed per row - the depth ledger's pattern (#55).
    The old shape opened/closed the file per pano over sshfs, and carried a dead 'update' branch that, when
    the #46 dtype mismatch made it reachable, rewrote the ENTIRE file per pano with mode='w' - O(n^2) per
    run, and a crash mid-rewrite truncated the only image ledger in place.
    """

    def __init__(self, storage_path):
        """@raises IMAGE_LEDGER_UNUSABLE_ERRORS when the ledger cannot be read or parsed (see progress_check);
        the phases construct it through _read_image_ledger, which turns that into a sat-out phase."""
        self.path = os.path.join(storage_path, "pano_id_log.csv")
        if exists(self.path):
            self.ids, self.prior_total, self.prior_success, self.prior_fail = progress_check(self.path)
        else:
            self.ids, self.prior_total, self.prior_success, self.prior_fail = set(), 0, 0, 0
        self._file = None
        self._writer = None

    def __enter__(self):
        ledger_existed = exists(self.path)
        self._file = open(self.path, 'a', newline='')
        # lineterminator='\n': csv.writer's excel default is '\r\n', but every existing image ledger was
        # written by pandas to_csv, whose default is os.linesep - '\n' on the Linux scraper boxes. Without
        # this pin, appending to a years-old ledger would mix line endings in one file and hand ops greps a
        # trailing '\r' on the downloaded column.
        self._writer = csv.writer(self._file, lineterminator='\n')
        if not ledger_existed:
            # Only a ledger this run CREATES gets the three-column header. An existing store keeps its
            # two-column one above three-field rows, which looks wrong to a person running `head -1` and is
            # correct anyway: rewriting a production ledger in place is the O(n^2) truncate-on-crash path
            # the docstring warns about, over a file that is the only record of what has been scraped.
            # progress_check reads by position and skips the header by value, so a stale one is inert.
            self._writer.writerow(['pano_id', 'downloaded', 'fetched_at'])
            self._file.flush()
            # Group-writable like depth_log.csv: other lab users' runs append to the same store.
            try:
                os.chmod(self.path, 0o664)
            except OSError:
                # Lost the exists()/open() race to another user's run: their file, their modes. The ledger is
                # already open and writable, so this must not take the phase down - the same call in both
                # downloaders' shard-dir setup swallows it for the same reason.
                pass
        return self

    def record(self, pano_id, downloaded, fetched_at):
        """Append one `pano_id,downloaded,fetched_at` row, flush it, and remember the id."""
        self._writer.writerow([pano_id, downloaded, fetched_at])
        self._file.flush()
        self.ids.add(pano_id)

    def __exit__(self, *exc_info):
        self._file.close()
        # Explicitly falsy: a truthy return would swallow SIGTERM's SystemExit(143) mid-phase, and the run would
        # carry on into the next phase and exit 0 (#49). The inline `with open(...)` this replaced could not.
        return False


# Consecutive permanent (downloaded=0) verdicts from ONE source that stop this run ledgering that source
# (#113). A source absent from this table has no breaker at all; every source supported today has an entry.
#
# The failure this guards is not a property of any pano: a Mapillary token that has lost the needed scope
# would be answered the way Meta's Graph family commonly answers a permission-denied field - by OMITTING it
# from an otherwise-healthy 200 record - which is byte-for-byte the shape original_rendition_url is required
# to read as a permanent verdict (#99). No body check can separate the two, so the defence cannot be one; a
# breaker does not depend on knowing which way it goes. The cost of being wrong is asymmetric and measured:
# a permanent row is never revisited, and undoing 161 of them on 2026-09-01 meant hand-editing
# pano_id_log.csv on the shared store.
#
# Keyed on source rather than on the no-rendition verdict because the base rates differ by over two orders
# of magnitude. Measured over the production ledgers 2026-09-06: richmond-va, the only Mapillary city, has 0
# permanent verdicts in 9,229 rows - the whole corpus, after the 2026-09-05 catch-up - while the large GSV
# cities run 7.9-8.4% (seattle-wa 14,603/183,682, chicago-il 22,985/272,755), because retired imagery is
# permanent and ordinary. Rule of three bounds the Mapillary rate at 3/9,229 = 0.0325%, so the measured
# separation is 8.427/0.0325 = 259x. (It read "three orders" until the 2026-09-09 review; that would need the
# Mapillary rate under 0.0084%, which 9,229 rows cannot establish - it would take ~35,700 clean ones.)
# At 8.4% three in a row arrives about every 1,700 panos, so a source-blind breaker would stop a healthy GSV
# city roughly that often - most nights during a backfill, less for a mature city attempting fewer. Keying it this way also means a new source (#110) declares its
# own threshold rather than growing a second bespoke breaker.
#
# Three rather than one, for MAX_CONSECUTIVE_UNDERSIZED's reason (refetch_panos.py): one image legitimately
# without a rendition is not impossible, three in a row is not that. The loop shuffles its candidates, so
# even at a rate the measurement cannot rule out (under 0.033%, rule of three on 0/9,229) three adjacent
# legitimate verdicts is not a run this fleet will see.
#
# Panoramax (#110) takes an entry as of its first city, and is the source with the widest permanent-verdict
# exposure: three shapes found one, against Mapillary's one. Two of them are wholesale failures wearing a
# per-pano face. An affirmed non-360 field of view is refused because a flat picture stored as
# `<pano_id>.jpg` crops plausibly and wrongly - but 323 of the 1,000 pictures in the Bayonne bbox ARE flat
# 92-degree photographs (reports/2026-09-08-panoramax-api.md), and the only thing keeping them out of the
# corpus is that the app filters its own search to 360. That filter is a property of the layer above, which
# this scraper cannot verify; if it ever stops holding, every flat picture the app hands us is written off
# permanently. Likewise a missing `hd` asset, which one federated instance could stop publishing for all of
# its pictures at once. The candidates are shuffled, so at the ~32% flat rate a broken filter would produce
# would trip this within about ninety panos on the first night, and a trip is exit 1 and cron mail - the
# loud, correctable direction. Three legitimate ones adjacent in a shuffled healthy corpus is not.
#
# GSV (#166) takes an entry too, sized for its base rate rather than at 3. Its permanent verdict rests on
# two black probe tiles that both came back 200 (#175) - the one other GSV verdict, a photo host's 400 for a
# photosphere of a refused form (#223), is excluded from this count below - and a retired pano is answered exactly that way - so
# if the cbk endpoint ever answered black 200s across the board, every unattempted GSV pano in the city
# would be written off in one night with exit 0 and no mail. The push-back breaker below cannot see that: it
# counts refusals, and a black 200 is not one. Why 50 and not 3: a retired GSV pano is an ordinary verdict
# (7.9-8.4% of the mature ledgers above, ~52% of labelled panos fleet-wide), and a first-night backfill's
# share is its own - unmeasured, so ASSUME it could be 80-90%. The candidates are shuffled (below), so a natural run is a run of independent
# draws, and the expected panos between runs of k at retired share p is (1 - p^k) / ((1 - p) p^k): at 0.8, a
# run of 3 every ~5 panos but a run of 50 every ~350k; at 0.9, every ~1,900 (30 would be every ~230, which
# is why not the issue's 30). A wholesale black-200 outage still trips within 50 panos on its first night.
# The cost of a true trip is 49 false rows per city per night rather than Mapillary's 2, filterable by fetched_at.
# PROVISIONAL: the value is to be re-set from a fleet measurement (the longest natural run of consecutive
# GSV downloaded=0 verdicts per city per night), and this line is the one to change.
GSV_MAX_CONSECUTIVE_PERMANENT = 50
MAX_CONSECUTIVE_PERMANENT_FAILURES = {'mapillary': 3, 'panoramax': 3, 'gsv': GSV_MAX_CONSECUTIVE_PERMANENT}
# The first thing to check after a GSV trip, in the end-of-phase summary in place of the credentials line.
GSV_TRIP_CHECK = ("Check whether the cbk endpoint is answering black tiles (a sample of those ids still opening in "
                  "Street View means it is; docs/ops.md, 'When the image phase stops trusting a source')")


# --- The GSV push-back breaker (#162) ---------------------------------------------------------------------
#
# NOT the table entry above. #113 counts permanent verdicts, and 8.4% of a mature GSV ledger is an ordinary
# retired pano, so GSV's entry there is 50, not 3 (#166). This breaker counts something else: Google REFUSING this host (gsv.pushback_reason - a tile 429/403, an interstitial, or
# a zoom-probe RetryError carrying 429/403), which is never a verdict and so is never ledgered. The rules differ
# accordingly: only a GSV success or fallback_success resets the count (a transient, a skip, a permanent verdict
# and any other source's outcome neither count nor reset); a trip withholds nothing, because there are no rows
# to withhold; and a trip writes the block latch and forfeits the depth pace, because tiles and photometa leave
# the same IP. Three for MAX_CONSECUTIVE_UNDERSIZED's reason (refetch_panos.py): one refusal can be a blip,
# three in a row in a shuffled list is the host being refused.
GSV_MAX_CONSECUTIVE_PUSHBACK = 3
# The threshold while the block latch is fresh: probation, not a stand-down (see download_panorama_images).
GSV_PUSHBACK_PROBATION = 1

# Mapillary refusing this run (#239): consecutive Mapillary panos for which mapillary.pushback_reason is set -
# a 429 past the retry adapter, or the token refused. Its own block beside #162's, not a table entry in it:
# there is no latch (the depth phase never asks Mapillary for anything), no probation, and the summaries,
# the per-pano line and reports/scripts/fleet_thresholds.py's regexes are worded for Google. Three for
# MAX_CONSECUTIVE_UNDERSIZED's reason. A trip exits 1 and leaves image_stop alone: 'blocked' would stop a
# later max-runtime stop being recorded and switch off images-no-success's budget arm for a mixed city's GSV.
MAPILLARY_MAX_CONSECUTIVE_PUSHBACK = 3

# The stop reason a push-back trip records under 'image_stop'. The depth phase's DEPTH_STOP_BLOCKED spelling,
# pinned equal by a test: scrape_queue reads 'blocked' as "do not spend an extra pass on this city".
STOP_BLOCKED = 'blocked'


def _found_file_is_whole(storage_path, pano_id, tag):
    """Whether the .jpg an image phase found on disk, unledgered, is a whole JPEG (#239).

    Only reached for a file this run did not write and no earlier run ledgered: the runner's own writes are
    atomic and checked before the rename, so this is a file another tool put there (a store assembled partly by
    another downloader, a copy that died partway), or one whose ledger row was lost. Before #239 it was ledgered
    `1` on os.path.isfile alone, and a truncated one became permanent. A file only a full decode accepts is
    whole, with an INFO line; one both refuse gets one ERROR line naming the path.
    """
    path = store_sftp.local_final_path(storage_path, pano_id, store_sftp.IMAGE_SUFFIX)
    if not os.path.isfile(path):
        # Nothing on disk to judge. Every downloader returns `skipped` only after os.path.isfile, so this is a
        # file removed since (its row is then the pre-#239 behaviour) or a test double's skip.
        return True
    verdict = common.stored_jpeg_verdict(path)
    if verdict == common.STORED_JPEG_DECODED:
        logging.info("%s: %s fails the end-of-image check but decodes in full; ledgered as whole", tag, path)
    elif verdict == common.STORED_JPEG_INCOMPLETE:
        logging.error("%s: %s is on disk but is not a whole JPEG; not ledgered, file left in place (#239)",
                      tag, path)
        return False
    return True


def _report_incomplete_on_disk(stop_reasons, tag, count, first_path):
    """The end-of-phase report for _found_file_is_whole's refusals: both channels, and the run condition."""
    message = ("%s: WARNING - %d file(s) found on disk are not whole JPEGs (first: %s). They were not ledgered "
               "and were left in place; run verify_store.py, or see docs/ops.md, 'A stored file that is not a "
               "whole JPEG'." % (tag, count, first_path))
    logging.error("%s", message)
    print(message)
    note_condition(stop_reasons, CONDITION_INCOMPLETE_ON_DISK, '%d file(s), first %s' % (count, first_path))


def _read_image_ledger(storage_path, stop_reasons, tag):
    """Construct the phase's ImageLedger, or report why it cannot be and return None (#203).

    Both image phases - the scrape and the store pull - read the ledger here, so the unusable arm has one
    definition. None means "sit the run out": the caller returns before attempting a pano, so the ledger is left
    byte-for-byte as it was (store state; the repair is a hand edit, docs/ops.md) and nothing is requested.
    Degrading to "nothing is ledgered" instead would re-request the whole corpus, and a partial read every pano
    after the bad line - permanent downloaded=0 verdicts included - against the providers, every night. The
    depth phase's policy for its own ledger (#189), and the same two channels plus a condition: stdout for
    tonight's message, scrape.log for next week, and `image-ledger-unusable` so the night fails although the
    exit code does not change. image_stop is left as it was (None): the depth phase leaves depth_stop alone on
    its own unusable-ledger exit, and None keeps scrape_queue from spending an extra pass on a phase that would
    only sit out again.

    @param tag The phase's log prefix ('IMAGEDOWNLOAD' or 'STOREPULL').
    @return The ImageLedger, or None when the ledger cannot be read or parsed.
    """
    try:
        return ImageLedger(storage_path)
    except IMAGE_LEDGER_UNUSABLE_ERRORS as e:
        path = os.path.join(storage_path, "pano_id_log.csv")
        logging.error("%s: Cannot read %s (%s); skipping the image phase", tag, path, str(e))
        print("%s: WARNING - cannot read the image ledger (%s). Skipping the image phase." % (tag, e))
        note_condition(stop_reasons, CONDITION_IMAGE_LEDGER, 'cannot read %s: %s' % (path, e))
        return None


def download_panorama_images(storage_path, pano_infos, run_start_monotonic=None, max_runtime_minutes=None,
                             tripped_sources=None, stop_reasons=None, block_latch_path=None,
                             pace_state_path=None, image_stats=None):
    """Download every eligible pano, ledgering each permanent verdict, and return the log.csv counters.

    @param tripped_sources An optional set the phase adds each breaker-tripped source to - #113's
        permanent-verdict breaker, or 'gsv' for the push-back breaker (#162). An out-parameter
        rather than a sixth return value on purpose: the returned tuple IS log.csv fields 7-11 and
        log_analyzer reads those positionally, so widening it with a field that is not a log column is how a
        transposition gets introduced - the trap TestEveryDownloadResultLandsInItsOwnCounter exists for.
        (refetch_panos.refetch_pano takes `measurements` the same way, for the same reason.)
    @param stop_reasons An optional dict the phase records why it stopped early into, under 'image_stop' -
        STOP_MAX_RUNTIME, STOP_BLOCKED when Google's push-back stopped GSV (#162), or left as None if it
        worked through its whole list. Same out-parameter reasoning
        as tripped_sources, and the depth phase fills 'depth_stop' in the same dict. scrape_queue reads it
        to decide who still has work (#43); nothing here or in log.csv depends on it.
    @param block_latch_path, pace_state_path Where a push-back trip writes the block latch and forfeits the
        depth pace (gsv.record_google_refusal). None falls through gsv.image_host_state_paths - the module
        paths DownloadRunner.run sets, then the host defaults - and photometa's refusals (#74) are held to the
        same pair for the loop's duration, so the two can never write different files.
    @param image_stats An optional dict the phase sets 'raised' in on its way out: this run's attempts that
        RAISED - unledgered, so retried next run; mostly transient, though some (a retired Mapillary image)
        raise on every run - which is log.csv field 20 (#182). Exactly the count `images-no-success` reads: a
        GSV push-back is a raise, a FrameDisagreementError is not (Google answered), and a skip is neither. Set
        only at the end, so a phase that crashes leaves it unset and the field blank. An out-parameter for
        tripped_sources' reason: the return tuple IS fields 7-11.
    @return log.csv fields 7-11 (success, fallback success, failed, skipped, total), or None when the image
        ledger could not be read or parsed and the phase sat the run out without attempting a pano (#203;
        _read_image_ledger). None, not five zeros: zeros would read as an image corpus of 0 and a drop in prior
        failures, where blank fields say the phase never finished. image_stats and image_stop are left unset.
    """
    success_count, skipped_count, fallback_success_count, fail_count, total_completed = 0, 0, 0, 0, 0
    # A before/after difference, not the memory's total: a second phase in the same process (a test, or an
    # in-process caller) must report only its own flagged stitches. gsv counts there because download_pano's
    # return value is the ledger contract and must not be widened (#179, #213 S2).
    edge_bands_before = gsv._edge_band_run.saved
    kept_larger_before = gsv._served_larger_run.kept     # #185 Part 2, the same before/after shape

    # The attempted-pano ledger, in 'storage' alongside the pano results (see progress_check for semantics).
    # Reading it here; the append handle is opened by the `with` below. Unusable: sit the run out (#203).
    ledger = _read_image_ledger(storage_path, stop_reasons, 'IMAGEDOWNLOAD')
    if ledger is None:
        return None
    df_id_set, prior_total = ledger.ids, ledger.prior_total
    prior_success, prior_fail = ledger.prior_success, ledger.prior_fail
    # Seed counters from the log so "skipped" in the progress line includes panos already
    # downloaded on previous runs (same semantics as the original code).
    skipped_count = prior_success
    fail_count = prior_fail
    total_completed = prior_total
    # Partition before attempting anything, then shuffle - the depth phase's pattern (gsv.download_depth_maps).
    # Iteration order is otherwise the server's, and since #41 a transiently-failing pano is never ledgered, so
    # it keeps its place at the head of that order forever: a cluster of panos that fail every night would be
    # re-attempted first every night, spending --max-runtime before the loop ever reaches new work. Ledgering
    # every attempt used to guarantee the frontier advanced; nothing does now, so the shuffle has to.
    # This also covers the #40 fallback: if /adminapi/panos itself ever returns a source-clustered list,
    # filter_supported_sources preserving that order no longer starves the sources behind the first cluster.
    candidates = [p for p in pano_infos if p['pano_id'] not in df_id_set]
    # Denominator = previously logged + panos we'll attempt this run, so it can never be exceeded.
    total_panos = prior_total + len(candidates)
    random.shuffle(candidates)

    # Breaker state, per source and per run (#113). `tripped` is shared with the caller when it passed a set.
    consecutive_permanent = {}
    tripped = set() if tripped_sources is None else tripped_sources
    # Panos the breakers left unattempted, per source, so each summary counts only its own.
    unattempted = collections.Counter()
    # The push-back breaker (#162): GSV only, its own count, and `refused` - the sources tripped by Google's
    # refusal rather than by permanent verdicts - keeps #113's repair advice out of its summary.
    consecutive_pushback = 0
    refused = set()
    # The Mapillary push-back stop (#239): its own count, last reason, and whether it is what tripped Mapillary
    # (so #113's "false downloaded=0 rows" summary is not printed for it).
    consecutive_mapillary_pushback, last_mapillary_pushback, mapillary_refused = 0, None, False
    # One resolution order for both halves of the phase that touch this host's standing (#172 final review,
    # cross-PR item 4): the breaker uses these, and the loop below scopes photometa's module paths to them.
    latch_path, pace_state_path = gsv.image_host_state_paths(block_latch_path, pace_state_path)
    last_pushback = None
    latch_written = False
    # Probation, not a stand-down (#162 D5). A fresh latch means Google refused this host recently - maybe the
    # depth phase, after a SINGLE photometa refusal from another endpoint - so the first refusal of our own is
    # believed. Standing images down on read would let one interstitial stop the whole fleet's images for six
    # hours. Read once, at zero requests; information, not the night's alarm, so no WARNING token.
    latched_hours = gsv.fresh_block_latch_hours(latch_path)
    if not any(p.get('source') == 'gsv' for p in candidates):
        latched_hours = None    # nothing of Google's to put on probation, so nothing to announce
    if latched_hours is None:
        pushback_limit = GSV_MAX_CONSECUTIVE_PUSHBACK
    else:
        pushback_limit = GSV_PUSHBACK_PROBATION
        logging.info("IMAGEDOWNLOAD: block latch %s set %.1fh ago; GSV images on probation (one refused pano "
                     "stops them)", latch_path, latched_hours)
        print("IMAGEDOWNLOAD: Google refused this host %.1f hours ago (latch %s); GSV images run on "
              "probation - one refused pano stops them." % (latched_hours, latch_path))
    # For `images-no-success` (#161): attempts the source answered with a verdict, and attempts that raised.
    # A skip is neither - it never contacted the source.
    answered, raised = 0, 0
    # Of `raised`: photo-host answers about one photosphere (gsv.is_photo_host_answer), which log.csv field 20
    # counts and `images-no-success` sets aside - it is neither a raise nor an answer there, like a skip.
    photo_host_answers = 0
    # Panos refused for a frame disagreement (#185), and the first one's text for the condition's detail.
    frame_refusals, first_frame_refusal = 0, None
    # #185 Part 2, switch on only (#243 review N1): retired panos beside a kept original no copy can be made from
    # (gsv.KeptOriginalRetiredError), and the first one's original, for the served-larger-kept detail.
    retired_beside_original, first_retired_original = 0, None
    raise_seconds = 0.0     # monotonic seconds spent in attempts that raised, for the budget arm's duration gate
    # Files found on disk that are not whole JPEGs (#239), and the first one's path for the condition's detail.
    incomplete_count, first_incomplete = 0, None
    # #184: dimensionless GSV panos, counted by gsv on its per-run memory; read as a difference so a caller that
    # runs the phase twice in one process (the tests, a second city in-process) reports only this phase's.
    photometa_run = gsv._photometa_run
    frames_before = photometa_run.frames_from_photometa, photometa_run.frames_unknown

    with ledger, gsv.scoped_image_host_state(latch_path, pace_state_path):
        for pano_info in candidates:
            pano_id = pano_info['pano_id']
            # candidates is already filtered against the ledger; this still catches a duplicate id surviving
            # intake, which would otherwise be downloaded and ledgered twice.
            if pano_id in df_id_set:
                continue
            source = pano_info.get('source')
            if source in tripped:
                # Not attempted, not counted, not ledgered: the breaker's whole point is that this source's
                # answers are not trustworthy tonight, so the pano comes back next run untouched (#41).
                unattempted[source] += 1
                continue
            if max_runtime_minutes is not None and run_start_monotonic is not None:
                # time.monotonic, not the wall clock: an NTP step or DST transition must not stretch or shrink
                # the budget (#51).
                elapsed_minutes = (time.monotonic() - run_start_monotonic) / 60.0
                if elapsed_minutes >= max_runtime_minutes:
                    print("IMAGEDOWNLOAD: Max runtime of %.1f minutes reached (%.1f elapsed). Stopping." % (max_runtime_minutes, elapsed_minutes))
                    # Recorded only HERE, where the phase actually gave up with panos still in its list -
                    # not wherever --max-runtime is merely set. A city that finished its list inside the
                    # budget must report no stop at all, or the queue re-runs it for nothing.
                    # Never over 'blocked': in a mixed-source city a GSV trip can come first, and it is the
                    # stop the queue must read - it re-runs a 'max-runtime' city, not a blocked one.
                    if stop_reasons is not None and stop_reasons.get('image_stop') is None:
                        stop_reasons['image_stop'] = STOP_MAX_RUNTIME
                    break
            start_time = time.time()
            attempt_start = time.monotonic()
            print("IMAGEDOWNLOAD: Processing pano %s " % (pano_id))
            pushback = None
            mapillary_pushback = None
            incomplete_on_disk = False
            try:
                result_code = download_pano(storage_path, pano_info)
                # A skip is a file on disk with no ledger row (candidates exclude ledgered ids), so it is the one
                # outcome where the phase is about to ledger bytes it did not write (#239). result_code stays
                # `skipped`, so every counter and breaker below treats it as a skip: neither a raise nor an
                # answer, and it neither counts toward nor resets any breaker.
                incomplete_on_disk = (result_code == DownloadResult.skipped
                                      and not _found_file_is_whole(storage_path, pano_id, 'IMAGEDOWNLOAD'))
                if incomplete_on_disk:
                    fail_count += 1
                    incomplete_count += 1
                    if first_incomplete is None:
                        first_incomplete = store_sftp.local_final_path(storage_path, pano_id,
                                                                       store_sftp.IMAGE_SUFFIX)
                elif result_code == DownloadResult.success:
                    success_count += 1
                elif result_code == DownloadResult.fallback_success:
                    fallback_success_count += 1
                elif result_code == DownloadResult.skipped:
                    skipped_count += 1
                elif result_code == DownloadResult.failure:
                    fail_count += 1
                if incomplete_on_disk:
                    downloaded = None   # not ledgered: the file is left as it is, and reported
                else:
                    downloaded = 0 if result_code == DownloadResult.failure else 1

            except Exception as e:
                # Transient (network, storage, a bug): counted in THIS run's failures but NOT ledgered, so
                # the pano is re-attempted next run - the depth ledger's semantics (#41). Only the
                # downloader's own verdict (DownloadResult.failure above: the source has nothing for this
                # pano) is permanent and writes the terminal 0-row.
                fail_count += 1
                downloaded = None
                result_code = None      # not a verdict, so the breaker below neither counts nor forgives it
                frame_refused = isinstance(e, gsv.FrameDisagreementError)
                photo_host_answer = gsv.is_photo_host_answer(e)
                # Google answered "no imagery" beside a kept original (#243 review N1): an answer like a frame
                # refusal, with its own count. Only the retired case: a read-back mismatch stays a raise.
                kept_original_retired = isinstance(e, gsv.KeptOriginalRetiredError)
                if frame_refused:
                    # The one counting path for every arm that refuses a frame (#185): photometa's, the
                    # probe's, and any later check that raises the same exception.
                    frame_refusals += 1
                    if first_frame_refusal is None:
                        first_frame_refusal = str(e)
                if kept_original_retired:
                    retired_beside_original += 1
                    if first_retired_original is None:
                        first_retired_original = e.native_path
                pushback = gsv.pushback_reason(e) if source == 'gsv' else None
                mapillary_pushback = mapillary.pushback_reason(e) if source == 'mapillary' else None
                # A raise's own duration rides on its ERROR line (#178 step 1): scrape.log is the one durable
                # per-raise record, and the `--- N seconds ---` line below is a print, so it never reaches the
                # file. Read ONCE here and added to raise_seconds below as the same value, so the logged
                # figure and the budget arm's are identical by construction (#229 review; a second clock read
                # also counted the logging call). Only on the lines that count as a raise (a frame refusal is
                # an answer, so its line is unchanged). A SUFFIX, so the text before it (the ops grep's
                # `(HTTP N)`, fleet_thresholds' RAISE_RE) is unchanged.
                attempt_seconds = time.monotonic() - attempt_start
                if pushback is not None:
                    # The ONE line a refused pano gets (#162): fetch_pano_image raises a refusal without
                    # logging, and backoff logs nothing. `(HTTP N)` is what the ops grep keys on.
                    logging.error("IMAGEDOWNLOAD: Failed to download pano %s (%s): refused by Google: %s "
                                  "(after %.1f s)", pano_id, pushback, str(e), attempt_seconds)
                elif frame_refused or kept_original_retired:
                    logging.error("IMAGEDOWNLOAD: Failed to download pano %s due to error %s", pano_id, str(e))
                else:
                    logging.error("IMAGEDOWNLOAD: Failed to download pano %s due to error %s (after %.1f s)",
                                  pano_id, str(e), attempt_seconds)
            else:
                frame_refused = photo_host_answer = kept_original_retired = False

            # A push-back (#162) counts as RAISED: it is Google refusing this host, not an answer about any
            # pano, so a night of refusals and network errors with nothing answered is still no success. The
            # BUDGET arm never fires on a trip: a trip records image_stop='blocked', which its
            # `== STOP_MAX_RUNTIME` excludes. The COUNT arm can - a transient does not reset the push-back
            # count, so enough network raises between refusals reach the minimum before the trip - and then
            # both are reported, deliberately: those raises were real, and the trip books the city failed
            # through `tripped` either way.
            if result_code is None and not (frame_refused or kept_original_retired):
                raised += 1
                if photo_host_answer:
                    # Field 20 counts it (unledgered, retried), `images-no-success` does not, in EITHER tally:
                    # a photo the host 404s says nothing about whether this run could download (seattle-wa's
                    # 13 failed every night from 2026-11-07), and counting it as an answer would let a
                    # perennial 404 mask a real outage of the city's other panos. gsv.is_photo_host_answer.
                    photo_host_answers += 1
                else:
                    raise_seconds += attempt_seconds
            elif result_code != DownloadResult.skipped:
                # A frame disagreement (#74) is unledgered like a raise, but it is Google ANSWERING - the pano
                # has its own WARNING and an app-side remedy - so for `images-no-success` it is an answer: ten
                # of them on a mature city served nothing new would otherwise alarm nightly at "the network,
                # the store, or a bug" (#174 final review, cross-PR note 3). A KeptOriginalRetiredError is the
                # same: it exists only when Google answered tonight (#243 review N1).
                answered += 1

            limit = MAX_CONSECUTIVE_PERMANENT_FAILURES.get(source)
            if limit is not None:
                # `downloaded == 0` is exactly the permanent verdict. ONLY A REAL SUCCESS RESETS - not a
                # transient failure, and not a skip.
                #
                # A transient reset was the first version of this and it defeated the breaker on the exact
                # fault it was built for (2026-09-09 review). Mapillary answers "does not exist OR missing
                # permissions" with 400/100/33, which raises; and every retired image answers that way on
                # EVERY run, forever, because a transient is never ledgered and so is a candidate again the
                # next night. The scope-less token meanwhile produces the other shape, the omitted-field 200
                # that IS the permanent verdict. So in a mature city the candidate set is mostly retired
                # images shuffled uniformly among the live ones, every one of them resetting the count: the
                # run writes false permanent rows for most of the live panos and may never trip at all. The
                # bound the breaker advertises has to be a bound per run, and a raise is not evidence that
                # the source is answering honestly - it is no evidence about the source at all.
                #
                # A skip does not reset either, and for a stronger reason: it is os.path.isfile() returning
                # true, so the source was never contacted.
                #
                # A GSV photosphere's verdict neither counts nor resets (#223). It comes from the photo host
                # refusing the photo id's form, never from cbk, so it is no evidence about the fault this breaker
                # exists to catch - cbk answering black 200s across the board. chicago-il holds 276 unledgered
                # ids of the refused forms and the candidates are shuffled, so on a quiet night the first run
                # after the verdict shipped would otherwise trip at 50 and leave the rest unattempted for nights.
                if downloaded == 0 and source == 'gsv' and gsv.photosphere_photo_id(pano_id) is not None:
                    pass        # a CAoS id that does not decode took the cbk path, so its verdict counts
                elif downloaded == 0:
                    consecutive_permanent[source] = consecutive_permanent.get(source, 0) + 1
                    if consecutive_permanent[source] >= limit:
                        tripped.add(source)
                        # Withheld deliberately, so tripping at 3 costs 2 false rows rather than 3: this
                        # verdict is the evidence that the source has stopped answering honestly, and writing
                        # off the pano that proved it is the one thing that must not happen.
                        downloaded = None
                        # Both channels, the depth phase's pattern: stdout is what cron mails tonight,
                        # scrape.log is what is still there next week when the ledger is being repaired.
                        logging.error("IMAGEDOWNLOAD: %d consecutive permanent failures from source %s. "
                                      "Stopping ledgering it for the rest of this run; its remaining panos "
                                      "are left unattempted and retry next run (#113).", limit, source)
                        print("IMAGEDOWNLOAD: WARNING - %d consecutive permanent failures from source %s. "
                              "That is a condition of the run, not of the panos, so nothing more from this "
                              "source is ledgered tonight." % (limit, source))
                elif result_code in (DownloadResult.success, DownloadResult.fallback_success):
                    consecutive_permanent[source] = 0

            if source == 'gsv':
                # The push-back breaker (#162) - see GSV_MAX_CONSECUTIVE_PUSHBACK for why it is not #113's.
                # Only Google's refusal counts and only a GSV success resets: a transient says nothing about
                # being refused, a skip never contacted Google, and a permanent verdict (black probe tiles)
                # proves nothing about being answered honestly.
                if pushback is not None:
                    consecutive_pushback += 1
                    last_pushback = pushback
                    if consecutive_pushback >= pushback_limit:
                        tripped.add(source)
                        refused.add(source)
                        if stop_reasons is not None:
                            stop_reasons['image_stop'] = STOP_BLOCKED
                        latch_written = gsv.record_google_refusal(latch_path, pace_state_path)
                        # Both channels: stdout is what the night's message carries, scrape.log what is
                        # still there next week. Worded from what record_google_refusal reports, because it
                        # never raises: a latch it could not write stands nothing down, here or in any later
                        # city, and saying otherwise would hide exactly that.
                        if latch_written:
                            latch_said = ("Block latch %s written, so the depth phase stands down too"
                                          % (latch_path,))
                        else:
                            latch_said = ("Block latch %s could not be written, so neither this run's depth "
                                          "phase nor a later city will know" % (latch_path,))
                        logging.error("IMAGEDOWNLOAD: Google refused %d consecutive GSV panos (%s). Stopping "
                                      "GSV images for the rest of this run; its remaining panos are left "
                                      "unattempted and retry next run. %s (#162).", consecutive_pushback,
                                      pushback, latch_said)
                        print("IMAGEDOWNLOAD: WARNING - Google refused %d GSV panos in a row (%s). Stopping GSV "
                              "images for this run. %s."
                              % (consecutive_pushback, pushback, latch_said))
                elif result_code in (DownloadResult.success, DownloadResult.fallback_success):
                    consecutive_pushback = 0
            elif source == 'mapillary':
                # The Mapillary push-back stop (#239), on #162's rule: only a refusal counts, only a success
                # resets. A transient (5xx, timeout, a retired image's 400) is no evidence either way, a skip
                # never contacted Mapillary, and a permanent verdict is #113's to count.
                if mapillary_pushback is not None:
                    consecutive_mapillary_pushback += 1
                    last_mapillary_pushback = mapillary_pushback
                    if consecutive_mapillary_pushback >= MAPILLARY_MAX_CONSECUTIVE_PUSHBACK:
                        tripped.add(source)
                        mapillary_refused = True
                        logging.error("IMAGEDOWNLOAD: Mapillary refused %d consecutive panos (%s). Stopping "
                                      "Mapillary images for the rest of this run; its remaining panos are left "
                                      "unattempted and retry next run (#239).", consecutive_mapillary_pushback,
                                      mapillary_pushback)
                        print("IMAGEDOWNLOAD: WARNING - Mapillary refused %d panos in a row (%s). Stopping "
                              "Mapillary images for this run." % (consecutive_mapillary_pushback,
                                                                  mapillary_pushback))
                elif result_code in (DownloadResult.success, DownloadResult.fallback_success):
                    consecutive_mapillary_pushback = 0
            total_completed = success_count + fallback_success_count + fail_count + skipped_count

            if downloaded is not None:
                # fetched_at goes LAST so the id and the verdict stay in columns 1 and 2, which is what every
                # `cut -d, -f1` / `-f2` and `awk -F, '$2 == 0'` in docs/ops.md reads. (A `grep ',0$'` does NOT
                # survive this - the row now ends in the stamp - which is why the docs no longer suggest one.)
                # It reuses log_timestamp for the same reason log.csv's column 1 does (#101): a stamp that
                # does not say which clock it is on is silently 7-8 hours out the moment a host is not on
                # UTC, and there is no second timestamp convention on this store to get that wrong differently.
                #
                # A skip gets a BLANK stamp. `skipped` is os.path.isfile() returning true: the pixels were
                # fetched by some earlier run whose row is missing - one killed between the atomic save and
                # this append, a ledger deleted as the force-retry lever docs/ops.md describes, a torn row the
                # reader dropped, a store assembled by copy. The only evidence of WHEN is the file's mtime,
                # and this row is never rewritten, so stamping now would relabel a 2019 fetch as today's for
                # ever - on exactly the question (which rendering is this?) the column exists to answer. Blank
                # means unknown, the same thing a two-field row from before #114 means.
                fetched_at = '' if result_code == DownloadResult.skipped else log_timestamp()
                ledger.record(pano_id, downloaded, fetched_at)

            print("IMAGEDOWNLOAD: Completed %d of %d (%d success, %d fallback success, %d failed, %d skipped)"
                  % (total_completed, total_panos, success_count, fallback_success_count, fail_count, skipped_count))
            print("--- %s seconds ---" % (time.time() - start_time))

    # Only the sources #113's breaker tripped: not #162's GSV refusal, and not #239's Mapillary refusal, which
    # ledgered nothing false either. (#113 cannot also trip a source the push-back stop already tripped: a
    # tripped source's remaining panos are never attempted.)
    verdict_tripped = tripped - refused - ({'mapillary'} if mapillary_refused else set())
    if verdict_tripped:
        # Both channels, like the per-trip message above: this is the half that carries the unattempted count
        # and the repair pointer, which is exactly what someone needs a week later reading scrape.log while
        # editing the ledger. It was print-only until the 2026-09-09 review.
        # What to check first depends on the source: cbk tiles carry no credentials, so GSV's advice is the
        # outage #166 guards (#215 review). Any other tripped source keeps the credentials line.
        checks = []
        if 'gsv' in verdict_tripped:
            checks.append(GSV_TRIP_CHECK)
        others = sorted(verdict_tripped - {'gsv'})
        if others:
            checks.append("Check that source's credentials before the next run" if not checks
                          else "check %s's credentials before the next run" % ', '.join(others))
        summary = ("IMAGEDOWNLOAD: WARNING - breaker tripped for %s; %d pano(s) were left unattempted and "
                   "nothing was ledgered for them, so they retry next run. %s, then look for false "
                   "downloaded=0 rows in pano_id_log.csv."
                   % (', '.join(sorted(verdict_tripped)), sum(unattempted[s] for s in verdict_tripped),
                      '; '.join(checks)))
        logging.error("%s", summary)
        print(summary)
    if refused:
        # Not #113's summary: a push-back trip ledgered nothing false, so there is no repair to point at.
        if latch_written:
            latch_said = "the depth phase stands down while the block latch %s is fresh" % (latch_path,)
        else:
            latch_said = ("the block latch %s could not be written, so nothing else on this host will stand "
                          "down for it" % (latch_path,))
        summary = ("IMAGEDOWNLOAD: WARNING - Google pushed back on GSV imagery (%s); %d pano(s) were left "
                   "unattempted and nothing was ledgered for them, so they retry next run. No ledger repair "
                   "is needed. Check this host for a rate limit before the next run; %s."
                   % (last_pushback, sum(unattempted[s] for s in refused), latch_said))
        logging.error("%s", summary)
        print(summary)

    if incomplete_count:
        _report_incomplete_on_disk(stop_reasons, 'IMAGEDOWNLOAD', incomplete_count, first_incomplete)

    if mapillary_refused:
        if last_mapillary_pushback == 'token refused':
            check = "Replace MAPILLARY_ACCESS_TOKEN before the next run"
        else:
            check = "Wait before the next run; a standalone run is safe to resume, since nothing was ledgered"
        summary = ("IMAGEDOWNLOAD: WARNING - Mapillary refused this run (%s); %d pano(s) were left unattempted "
                   "and nothing was ledgered for them, so they retry next run. No ledger repair is needed. %s."
                   % (last_mapillary_pushback, unattempted['mapillary'], check))
        logging.error("%s", summary)
        print(summary)

    if frame_refusals:
        # Both channels, the repo's rule for a warning that matters. Each refusal already printed its own
        # line; this is the count, which before #185 only a grep of scrape.log could produce. Worded WITHOUT the
        # phrase "frame disagreement" and logged below ERROR, because `grep "frame disagreement" scrape.log`
        # counts refusals and scrape.log carries one ERROR per refused pano (#207 review, finding 1).
        message = ("IMAGEDOWNLOAD: WARNING - %d pano(s) refused (frame-disagreement condition); not ledgered, "
                   "retried next run. See docs/ops.md#a-gsv-pano-refused-for-a-frame-disagreement"
                   % (frame_refusals,))
        logging.warning("%s", message)
        print(message)
        note_condition(stop_reasons, CONDITION_FRAME_DISAGREEMENT,
                       '%d pano(s) refused; first: %s' % (frame_refusals, first_frame_refusal))
        if stop_reasons is not None:
            stop_reasons['frame_refusals'] = frame_refusals
    framed = photometa_run.frames_from_photometa - frames_before[0]
    unframed = photometa_run.frames_unknown - frames_before[1]
    if framed or unframed:
        # Both channels (#184's acceptance criterion): the pano list had no width/height for these, so their
        # frame is Google's, not the app's - which is what the cropper reads labels against, and which no
        # frame check can compare. Information, not the night's alarm, so no WARNING token.
        summary = ("IMAGEDOWNLOAD: %d GSV pano(s) took their frame from photometa (no width/height in the pano "
                   "list); %d GSV pano(s) had no frame tonight (photometa unanswered, or not found while the "
                   "tile probe saw imagery) and retry next run." % (framed, unframed))
        logging.info("%s", summary)
        print(summary)

    # The condition's own raise count: field 20's `raised` less the photo-host answers it sets aside.
    alarm_raised = raised - photo_host_answers
    mean_raise_seconds = raise_seconds / alarm_raised if alarm_raised else 0.0
    budget_spent_on_raises = (alarm_raised >= 1 and mean_raise_seconds >= IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS
                              and stop_reasons is not None
                              and stop_reasons.get('image_stop') == STOP_MAX_RUNTIME)
    if answered == 0 and (alarm_raised >= IMAGE_NO_SUCCESS_MIN_RAISED or budget_spent_on_raises):
        # Every attempt raised and none was answered: the network, the store or a bug, not the panos. A
        # transient is never ledgered, so without this the only trace is one ERROR per pano in scrape.log and
        # a log.csv row that looks like a quiet night's retries (#161).
        #
        # The budget arm is the outage the minimum cannot see: when packets to Google are DROPPED rather than
        # refused, each pano's first request rides _request_session's five retries at a 30 s timeout, ~3.5
        # minutes per raise, so a 6-minute image share ends on max-runtime after two or three - never ten. A
        # phase whose whole budget went on raises is the same fact the minimum stands in for - but only when
        # the raises took the blackhole's minutes each, IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS: a mature city's
        # few slow perennial raisers can fill the share too, and one slow raise is not an outage (#174 review).
        # The wording up to "none was answered" is a parse target (reports/scripts/fleet_thresholds.py).
        set_aside = (' (%d photo-host answer(s) set aside)' % photo_host_answers) if photo_host_answers else ''
        message = ("IMAGEDOWNLOAD: WARNING - all %d attempted panos raised and none was answered%s; nothing was "
                   "ledgered, so they retry next run. Look at the errors in scrape.log." % (alarm_raised, set_aside))
        logging.error("%s", message)
        print(message)
        note_condition(stop_reasons, CONDITION_IMAGES_NO_SUCCESS,
                       '%d attempts raised, 0 answered, %.0f s per raise%s'
                       % (alarm_raised, mean_raise_seconds, set_aside))

    flagged_edge_bands = gsv._edge_band_run.saved - edge_bands_before
    if flagged_edge_bands:
        # Each pano already had its own WARNING on both channels as it was saved; this is the one end-of-phase
        # line and the condition that fails the night (#161). The panos ARE on the store, ledgered, so there is
        # no retry and no ledger repair: the morning's job is to look at them (docs/ops.md#edge-black-bands).
        message = ("IMAGEDOWNLOAD: WARNING - %d GSV pano(s) saved with a deep exact-black edge band (edge-band "
                   "condition); ledgered, listed by scan_black_bands.py. See docs/ops.md#edge-black-bands"
                   % (flagged_edge_bands,))
        logging.warning("%s", message)
        print(message)
        note_condition(stop_reasons, CONDITION_EDGE_BAND,
                       '%d pano(s) saved with a deep edge band; first: %s'
                       % (flagged_edge_bands, gsv._edge_band_run.details[edge_bands_before]))

    kept_larger = gsv._served_larger_run.kept - kept_larger_before
    served_larger_details = []
    if kept_larger:
        # #185 Part 2 (switch on only). Each pano already had its own WARNING on both channels; this is the one
        # end-of-phase line and the condition that fails the night. Worded without "frame disagreement", which
        # the ops grep counts refusals by. The panos are ledgered; the remedy is the app's record.
        message = ("IMAGEDOWNLOAD: WARNING - %d GSV pano(s) kept at Google's larger frame beside an app-frame copy "
                   "(served-larger-kept condition); the app's record is wrong. See "
                   "docs/ops.md#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records" % (kept_larger,))
        logging.warning("%s", message)
        print(message)
        served_larger_details.append("%d pano(s) kept at Google's larger frame; first: %s"
                                     % (kept_larger, gsv._served_larger_run.details[kept_larger_before]))
        if stop_reasons is not None:
            stop_reasons['served_larger_kept'] = kept_larger
    if retired_beside_original:
        # #243 review N1 (switch on only): raised every run and never ledgered, so without this the night exits 0
        # and nobody is told there is a decision to make. The same code as a kept pano - the same remedy page -
        # but its own line and its own half of the detail; not counted in `served_larger_kept`.
        message = ("IMAGEDOWNLOAD: WARNING - %d retired GSV pano(s) beside a kept original no copy can be made from "
                   "(served-larger-kept condition); not ledgered, retried next run. See "
                   "docs/ops.md#a-gsv-pano-kept-at-a-larger-frame-than-the-app-records" % (retired_beside_original,))
        logging.warning("%s", message)
        print(message)
        # The file's name, not its path: the detail is cut at CONDITION_DETAIL_MAX and may follow the kept half,
        # the queue's line already names the city, and the pano's own WARNING carries the full path.
        served_larger_details.append('%d retired pano(s) beside a kept original no copy can be made from; first: %s'
                                     % (retired_beside_original, os.path.basename(first_retired_original)))
    if served_larger_details:
        # ONE note: note_condition keeps a code's first detail only, so two notes would drop the second fact.
        note_condition(stop_reasons, CONDITION_SERVED_LARGER_KEPT, '; '.join(served_larger_details))

    if image_stats is not None:
        # Field 20 (#182). Here, not seeded before the loop: a phase that never got this far must leave the
        # field blank, not claim a night with nothing raised.
        image_stats['raised'] = raised

    logging.debug(
        "IMAGEDOWNLOAD: Final result: Completed %d of %d (%d success, %d fallback success, %d failed, %d skipped)",
        total_completed,
        total_panos,
        success_count,
        fallback_success_count,
        fail_count,
        skipped_count)

    return success_count, fallback_success_count, fail_count, skipped_count, total_completed


def _budget_spent(run_start_monotonic, max_runtime_minutes, prefix):
    """True (and says so on stdout) once --max-runtime is spent, on the monotonic clock (#51)."""
    if max_runtime_minutes is None or run_start_monotonic is None:
        return False
    elapsed_minutes = (time.monotonic() - run_start_monotonic) / 60.0
    if elapsed_minutes < max_runtime_minutes:
        return False
    print("%s: Max runtime of %.1f minutes reached (%.1f elapsed). Stopping."
          % (prefix, max_runtime_minutes, elapsed_minutes))
    return True


def _pull_in_batches(settings, storage_path, pano_ids, suffix, verifier, run_start_monotonic, max_runtime_minutes,
                     tripped, stop_reasons, stop_key, prefix):
    """Yield (chunk, {pano_id: PullOutcome}) one sftp session at a time - the store pull's loop (#30).

    Written once for both passes, so the budget check and the session-failure handling cannot drift apart.

    The budget is checked BEFORE each batch and never inside one, so a batch in flight overruns --max-runtime
    by at most store_sftp.BATCH_SIZE transfers. A stop is recorded in stop_reasons[stop_key] only here, where
    the pass gave up with ids still in its list - the image loop's rule.

    A StoreSessionError is a condition of the run, not of any pano (auth, host, host key, the cd probe): the
    pass stops with the rest unattempted, uncounted and unledgered, says so on BOTH channels - stdout is what
    cron mails tonight, scrape.log is what is still there next week - and adds store_sftp.STORE_SOURCE_NAME
    to `tripped`, which main() turns into exit 1. The message is already redacted by store_sftp.
    """
    for start in range(0, len(pano_ids), store_sftp.BATCH_SIZE):
        if _budget_spent(run_start_monotonic, max_runtime_minutes, prefix):
            if stop_reasons is not None:
                stop_reasons[stop_key] = STOP_MAX_RUNTIME
            return
        chunk = pano_ids[start:start + store_sftp.BATCH_SIZE]
        try:
            outcomes = store_sftp.pull_batch(settings, storage_path, chunk, suffix, verifier)
        except store_sftp.StoreSessionError as e:
            message = ("%s: WARNING - the pano store session failed, so this pass stopped with %d pano(s) "
                       "unattempted; nothing was ledgered for them and they retry next run. Check the "
                       "PS_SFTP_* settings and the city id. sftp said: %s"
                       % (prefix, len(pano_ids) - start, e))
            logging.error("%s", message)
            print(message)
            tripped.add(store_sftp.STORE_SOURCE_NAME)
            return
        yield chunk, outcomes


# What an `unplaced` pano needs. Not "retried next run": the next run meets the same full disk or dropped mount.
_UNPLACED_REMEDY = "a retry will not fix it: check local disk space and the mount"


def _report_pull_trouble(prefix, noun, outcome_counts):
    """The closing lines for outcomes an operator must hear about tonight, on BOTH channels (#155 review
    item 14): stdout is the night's message, scrape.log is what is still there next week. Per-pano detail
    stays in scrape.log only. `unplaced` is the one a retry will not fix - it is local storage (a full disk,
    a dropped mount) - so a run where every pano turned `unplaced` must not read as a quiet "N failed"."""
    messages = {
        store_sftp.PullOutcome.truncated:
            "%s: WARNING - %d %s arrived incomplete or unreadable and were discarded; not ledgered, retried "
            "next run; see scrape.log",
        store_sftp.PullOutcome.unplaced:
            "%s: WARNING - %d %s verified but could not be placed on local storage; not ledgered, and "
            + _UNPLACED_REMEDY + "; see scrape.log",
    }
    for outcome, template in messages.items():
        if outcome_counts.get(outcome):
            message = template % (prefix, outcome_counts[outcome], noun)
            logging.warning("%s", message)
            print(message)


def _partition_for_pull(storage_path, pano_ids, suffix, prefix):
    """Split ids into (to_pull, already_local, unsafe) without touching the network.

    A file already on disk is decided before any batching, so an already-complete store costs zero sessions.
    An id the batch cannot carry (store_sftp.is_batch_safe_id) is logged and never reaches sftp.
    """
    to_pull, local, unsafe = [], [], []
    for pano_id in pano_ids:
        if not store_sftp.is_batch_safe_id(pano_id):
            logging.warning("%s: pano %r skipped - its id cannot be written into an sftp batch", prefix, pano_id)
            unsafe.append(pano_id)
        elif os.path.isfile(store_sftp.local_final_path(storage_path, pano_id, suffix)):
            local.append(pano_id)
        else:
            to_pull.append(pano_id)
    return to_pull, local, unsafe


def pull_panos_from_store(storage_path, pano_infos, settings, run_start_monotonic=None, max_runtime_minutes=None,
                          tripped_sources=None, stop_reasons=None, image_stats=None):
    """Store-mode twin of download_panorama_images (#30): copy each pano off the Project Sidewalk store.

    Returns the same 5-tuple - log.csv fields 7-11 - with fallback_success fixed at 0, and seeds its counters
    from the ledger exactly as the image loop does.

    Ledger semantics, the part that must not drift: a pulled pano and one already on disk are ledgered
    downloaded=1; NOTHING else is ever ledgered. A pano the store does not hold tonight (absent), a transfer
    that failed verification (truncated), one that could not be placed, and an id the batch cannot carry
    are counted in this run's failures and left without a row, because the nightly scrape may add the pano
    tomorrow - "not on the store" is a fact about tonight, not about the pano. `fetched_at` is blank on every
    row: the provider was not contacted, and when it last was is not something the pull knows (docs/ops.md).

    MAX_CONSECUTIVE_PERMANENT_FAILURES is not consulted: there is no permanent verdict here for it to count.
    A failed SESSION stops the phase and adds store_sftp.STORE_SOURCE_NAME to tripped_sources (see
    _pull_in_batches). Candidates are shuffled before chunking, the image loop's reasoning: an absent pano is
    unledgered, so a stable order would put the same absent block in the first batch every night.

    image_stats, as download_panorama_images takes it, gets 'raised' = tonight's unledgered failures (absent,
    truncated, unplaced, unsafe id): with no permanent verdict here, that is the unledgered set (#182) - mostly
    transient, though an unsafe id fails every night for as long as it is in the list.

    An unusable ledger returns None before any session, as the image loop does (#203; _read_image_ledger): a
    partial read would re-pull every pano after the bad line, and an empty one the whole corpus.
    """
    tripped = set() if tripped_sources is None else tripped_sources
    ledger = _read_image_ledger(storage_path, stop_reasons, 'STOREPULL')
    if ledger is None:
        return None
    success_count = 0
    skipped_count = ledger.prior_success
    fail_count = ledger.prior_fail
    outcome_counts = collections.Counter()

    # dict.fromkeys: order-preserving dedupe, so a duplicate id surviving intake is pulled and ledgered once.
    candidate_ids = [pano_id for pano_id in dict.fromkeys(p['pano_id'] for p in pano_infos)
                     if pano_id not in ledger.ids]
    total_panos = ledger.prior_total + len(candidate_ids)
    to_pull, local, unsafe = _partition_for_pull(storage_path, candidate_ids, store_sftp.IMAGE_SUFFIX,
                                                 'STOREPULL')
    fail_count += len(unsafe)
    random.shuffle(to_pull)

    # #239: a file on disk is checked before it is ledgered. Here, not inside _partition_for_pull, which the depth
    # pull shares with DEPTH_SUFFIX - a JPEG check there would refuse every .depth.npz.
    incomplete = [pano_id for pano_id in local if not _found_file_is_whole(storage_path, pano_id, 'STOREPULL')]
    fail_count += len(incomplete)
    incomplete_ids = set(incomplete)

    with ledger:
        for pano_id in local:
            if pano_id in incomplete_ids:
                continue        # not ledgered, not touched, reported below
            # The scrape's `skipped`: the file is the resume marker, so register it with a blank stamp.
            skipped_count += 1
            ledger.record(pano_id, 1, '')

        for chunk, outcomes in _pull_in_batches(settings, storage_path, to_pull, store_sftp.IMAGE_SUFFIX,
                                                store_sftp.is_complete_jpeg, run_start_monotonic,
                                                max_runtime_minutes, tripped, stop_reasons, 'image_stop',
                                                'STOREPULL'):
            for pano_id in chunk:
                outcome = outcomes[pano_id]
                if outcome == store_sftp.PullOutcome.pulled:
                    success_count += 1
                    ledger.record(pano_id, 1, '')
                    logging.info("STOREPULL: pano %s pulled", pano_id)
                else:
                    fail_count += 1
                    outcome_counts[outcome] += 1
                    logging.warning("STOREPULL: pano %s %s; not ledgered, %s", pano_id, outcome.value,
                                    _UNPLACED_REMEDY if outcome == store_sftp.PullOutcome.unplaced
                                    else "retried next run")
            print("STOREPULL: Completed %d of %d (%d pulled, %d failed, %d skipped)"
                  % (success_count + fail_count + skipped_count, total_panos, success_count, fail_count,
                     skipped_count))

    total_completed = success_count + fail_count + skipped_count
    if outcome_counts[store_sftp.PullOutcome.absent]:
        message = ("STOREPULL: %d pano(s) not on the store tonight; not ledgered, retried next run"
                   % outcome_counts[store_sftp.PullOutcome.absent])
        logging.warning("%s", message)
        print(message)
    _report_pull_trouble('STOREPULL', 'pano(s)', outcome_counts)
    if incomplete:
        _report_incomplete_on_disk(stop_reasons, 'STOREPULL', len(incomplete),
                                   store_sftp.local_final_path(storage_path, incomplete[0], store_sftp.IMAGE_SUFFIX))
    if unsafe:
        message = ("STOREPULL: WARNING - %d pano id(s) cannot be written into an sftp batch and were skipped; "
                   "see scrape.log" % len(unsafe))
        logging.warning("%s", message)
        print(message)
    logging.debug("STOREPULL: Final result: Completed %d of %d (%d pulled, %d failed, %d skipped)",
                  total_completed, total_panos, success_count, fail_count, skipped_count)
    if image_stats is not None:
        image_stats['raised'] = len(unsafe) + sum(outcome_counts.values())
    return success_count, 0, fail_count, skipped_count, total_completed


def pull_depth_from_store(storage_path, gsv_pano_infos, settings, run_start_monotonic=None,
                          max_runtime_minutes=None, tripped_sources=None, stop_reasons=None):
    """--with-depth (#30): pull the stored .depth.npz for every GSV pano lacking one locally.

    Returns (pulled, failed, skipped, total) - log.csv fields 13-16. Covers the whole GSV corpus it is
    given (the depth phase's view: not narrowed by --all-panos, not tied to tonight's image candidates), so a
    re-run with --with-depth after an image-only pull still fetches the artifacts.

    Reads and writes NO depth_log.csv. None is needed: gsv.download_depth_maps ledgers an artifact it finds
    on disk without a row as `saved`, at zero requests, so a later Google-mode run reconciles for free. An
    absent artifact is expected (Google had no depth, so the store has none) and counts in field 14, which
    docs/ops.md already says is not an alert signal.
    """
    tripped = set() if tripped_sources is None else tripped_sources
    pano_ids = list(dict.fromkeys(p['pano_id'] for p in gsv_pano_infos))
    to_pull, local, unsafe = _partition_for_pull(storage_path, pano_ids, store_sftp.DEPTH_SUFFIX, 'STOREDEPTH')
    random.shuffle(to_pull)
    pulled, failed = 0, len(unsafe)
    outcome_counts = collections.Counter()
    for chunk, outcomes in _pull_in_batches(settings, storage_path, to_pull, store_sftp.DEPTH_SUFFIX,
                                            store_sftp.is_complete_npz, run_start_monotonic, max_runtime_minutes,
                                            tripped, stop_reasons, 'depth_stop', 'STOREDEPTH'):
        for pano_id in chunk:
            outcome = outcomes[pano_id]
            if outcome == store_sftp.PullOutcome.pulled:
                pulled += 1
                logging.info("STOREDEPTH: pano %s depth artifact pulled", pano_id)
            else:
                failed += 1
                outcome_counts[outcome] += 1
                logging.info("STOREDEPTH: pano %s depth artifact %s", pano_id, outcome.value)
        print("STOREDEPTH: Completed %d of %d (%d pulled, %d not pulled, %d skipped)"
              % (pulled + failed + len(local), len(pano_ids), pulled, failed, len(local)))
    # An absent artifact is expected (Google had no depth), so only the two troubles get a closing line.
    _report_pull_trouble('STOREDEPTH', 'artifact(s)', outcome_counts)
    return pulled, failed, len(local), pulled + failed + len(local)


# Fields per log.csv row: timestamp, 5 xml-stub, 6 image, 5 depth, 1 total duration, then the depth corpus
# size (#43) and tonight's raised image attempts (#182). Positional, parsed by our log-analyzer tooling. The full
# column table lives in docs/ops.md.
LOG_CSV_FIELD_COUNT = 20

# 1-based position of the depth corpus size - the number of GSV panos the depth phase was given. It is the one
# number the analyzer cannot derive from the other 18: field 16 says how many panos are resolved, and only this
# says out of how many, which is what a backfill's progress and ETA are computed from. Appended at the END of
# the row so no existing position moves, and written from the finally rather than after the depth phase because
# it is known before any phase runs - so a crashed run still records it. It is blank only on a row written before
# the count: the timestamp-only rows (a run that died in the pano-list fetch itself or between it and the
# phases, and the schema-drift stop (#161), which fetched the list but ran neither phase), and a stop in the
# instant before the count at the top of run_scraper_and_log_results, whose finally writes '' rather than a 0
# that would read as an empty city.
DEPTH_ELIGIBLE_FIELD = 19

# 1-based position of this run's image attempts that RAISED - unledgered, so retried next run; mostly transient,
# though some (a retired Mapillary image) raise on every run. It is the `raised` counter download_panorama_images
# keeps for `images-no-success`, and the one per-run figure field 9 cannot give (field 9 is prior + tonight,
# permanent + transient, so a steady set of transient failures adds the same number every night and nothing
# separates it out; #182). Appended last so no position moves. Blank, never 0, when the image phase did not
# finish: the phase fills it only on its way out.
IMAGE_RAISED_FIELD = 20


def log_timestamp(now=None):
    """This run's start_time for log.csv: ISO-8601 local time carrying an explicit UTC offset.

    It was `str(datetime.now())` - host-local time with nothing to say which clock that is (#101). That was
    only harmless while every scraper host ran UTC. The moment the schedule is pinned to a real timezone, or
    a host moves, every consumer that treats the column as UTC is silently off by the offset:
    log_analyzer.analyze compares it against `datetime.now(timezone.utc)`, and a 7-8 hour error is invisible
    at a multi-day staleness threshold right up until it isn't. A log line that does not say which clock it
    is on is also the direct reason a 13:30-Pacific slot read as "runs at 20:30, seems fine" for months.

    Always rendered through .astimezone(), so a naive argument picks up the host's offset and an aware one is
    converted rather than silently written without one - there is no way to call this and get a timestamp
    that omits the clock.

    Two deliberate details of the format:
      - space separator, not 'T', so the column stays byte-compatible with every `cut -d, -f1` and eyeball
        that reads it today. pandas' format="ISO8601" accepts either, and so does datetime.fromisoformat.
      - timespec='microseconds', so every row is the same width. str(datetime) omits ".ffffff" when the
        microsecond lands on exactly 0, which is why a long-lived log holds two widths and why read_log has
        to pin format="ISO8601" rather than let pandas infer. Fixing that at the source costs nothing here.
    """
    return (datetime.now() if now is None else now).astimezone().isoformat(sep=' ', timespec='microseconds')


def _duration_minutes(start_monotonic, end_monotonic):
    """A phase's log.csv duration, in whole minutes, measured on the monotonic clock.

    These were differences of wall-clock datetime.now() readings. That is safe on a UTC host, and stops being
    safe the moment the schedule is pinned to a DST-observing timezone (#101): the Pacific night window the
    queue runs in contains 02:00 local, so twice a year a run that spans the transition records a duration an
    hour out. log_analyzer's rule 4 flags a run over 3x the median, so the November transition would have
    produced a fleet-wide burst of "abnormally long run" warnings with nothing actually wrong. The budgets
    already moved to time.monotonic() for exactly this reason (#51); the durations they are compared against
    had not.
    """
    return int(round((end_monotonic - start_monotonic) / 60.0))


def write_log_csv_row(storage_location, fields):
    """Append one run's row to <storage_location>/log.csv, blank-padded to the full LOG_CSV_FIELD_COUNT columns.

    Blank means the phase never finished - visibly missing data, not a fake zero. If the append itself fails
    (the classic cause: the sshfs store went away mid-run), the joined row is printed to stderr before the
    exception escapes, so this run's counts survive somewhere cron can mail.
    """
    assert len(fields) <= LOG_CSV_FIELD_COUNT, \
        "log.csv row has %d fields, more than the %d the analyzer parses: %r" \
        % (len(fields), LOG_CSV_FIELD_COUNT, fields)
    row = ",".join(str(f) for f in fields + [''] * (LOG_CSV_FIELD_COUNT - len(fields)))
    log_path = os.path.join(storage_location, "log.csv")
    try:
        with open(log_path, 'a') as log:
            created = log.tell() == 0
            log.write("\n" + row)
    except BaseException:
        print("Failed to append this run's row to log.csv; it was: %s" % row, file=sys.stderr)
        raise
    if created:
        common.make_group_writable(log_path)  # like the ledgers: other lab users' runs append here too


def run_scraper_and_log_results(storage_location, image_pano_infos, depth_pano_infos, skip_depth,
                                max_runtime_minutes=None, max_depth_requests=None, min_depth_runtime=0.0,
                                depth_block_latch=None, depth_pace_state=None, stop_reasons=None,
                                store_settings=None, with_depth=False):
    """Run the image and depth phases and append this run's row to log.csv.

    Fields are accumulated as each phase completes and the row is written once, in a finally, padded to the
    full width with blanks. A crash mid-run therefore still yields a parseable full-width line that keeps every
    completed phase's counts (a failure in the depth phase must not discard what the image phase downloaded),
    while the phases that never finished stay visibly blank rather than turning into fake zeros (#49). The
    one field that is not a phase result - the depth corpus size, DEPTH_ELIGIBLE_FIELD - is known up front
    and lands on every row that gets this far, crashed or not. The last, IMAGE_RAISED_FIELD (#182), is the
    image phase's own report and is written whenever that phase finished, even if the depth phase then
    crashed. The try opens before the budget split, whose
    depth-ledger read is the slowest thing ahead of the phases, so a stop there still writes the row.

    @param storage_location Root of the pano store (log.csv and the ledgers live here).
    @param image_pano_infos Panos eligible for image download (narrowed by --all-panos).
    @param depth_pano_infos Every supported pano; the depth phase filters this to source == 'gsv' itself.
    @param min_depth_runtime Minutes of max_runtime_minutes reserved for the depth phase (see the flag's help).
    @param stop_reasons An optional dict each phase records what stopped it into ('image_stop', 'depth_stop').
        Both keys are seeded to None up front, so "the phase ran and nothing stopped it" is distinguishable
        from "the phase never got to run" - which is the whole distinction scrape_queue's extra passes turn
        on (#43).
    @param store_settings A store_sftp.StoreSettings to run in store mode (#30): the image phase becomes
        pull_panos_from_store, the reservation is not taken, and the depth phase never contacts Google - it
        is (0, 0, 0, 0), or pull_depth_from_store when with_depth is set. The row's layout is unchanged.
    @return The set of sources whose breaker tripped this run - #113's, or 'gsv' for Google's push-back
        (#162) - empty when none did - or
        store_sftp.STORE_SOURCE_NAME when a store-mode session failed (#30), the same alarm for the same
        reason: the run stopped trusting where its imagery comes from. It rides back rather than into
        log.csv: the row's fields are counts of work, parsed by position, and an alarm is not one - the exit
        code already delivers it through scrape_queue and cron mail. (Fields 19 and 20, the depth corpus size
        and tonight's raised image attempts, ARE counts of work, which is why they went into the row and the
        breaker did not.)
    """
    # The wall clock supplies the one thing it is good for - when this run happened, stamped with its offset
    # so a reader knows which clock that is (#101). Everything measuring an INTERVAL - the budgets (#51) and
    # every duration column - reads time.monotonic() instead, so an NTP step or a DST transition can neither
    # stretch a budget nor invent an hour of runtime.
    start_time = datetime.now()
    run_start_monotonic = time.monotonic()

    # The row's accumulator and the try that writes it come first, ahead of even the budget split: that split
    # reads the city's whole depth ledger off the store, and a stop there used to exit 143 with no row at all
    # (#187 review). depth_eligible starts as None rather than 0 because field 19 is a count - a stop before
    # it is known must leave it blank, never claim the city has no GSV panos.
    fields = [log_timestamp(start_time)]
    depth_eligible = None
    image_stats = {}     # field 20 (#182): filled by the image phase on its way out, so a crash leaves it blank
    tripped_sources = set()
    try:
        # Seeded before anything can stop: a key present and None means "this phase finished its list", which is
        # what tells scrape_queue the city is DONE rather than merely unobserved.
        if stop_reasons is not None:
            stop_reasons.setdefault('image_stop', None)
            stop_reasons.setdefault('depth_stop', None)

        # Depth maps are GSV-only; the depth phase's view of the corpus is computed up front because the budget
        # split below needs it too - and because its size is log.csv field 19, DEPTH_ELIGIBLE_FIELD (#43): the
        # denominator every progress figure for the backfill needs, and the one number nothing else in the row
        # carries.
        gsv_panos = [p for p in depth_pano_infos if p.get('source') == 'gsv']
        depth_eligible = len(gsv_panos)

        # Both phases share --max-runtime (it exists to keep the run inside its daily cron slot, per #38, and that
        # constraint doesn't care which phase spends the clock), but the image phase must leave the reserved tail so
        # an image backlog — a mapathon is the canonical case — can't starve the depth backfill night after night
        # (#43). The reservation is only taken when the depth ledger shows unresolved work: once a city is fully
        # backfilled the depth phase returns in milliseconds, and reserving for it would burn image throughput for
        # nothing. Depth still ends at the total, so slack from a light image night rolls to depth rather than being
        # lost. No reservation when depth is skipped: the image phase keeps the whole window.
        image_max_runtime = max_runtime_minutes
        if store_settings is None and max_runtime_minutes is not None and not skip_depth and min_depth_runtime > 0:
            depth_backlog = gsv.count_unresolved_depth(storage_location, gsv_panos)
            if depth_backlog:
                image_max_runtime = max(0.0, max_runtime_minutes - min_depth_runtime)
                print("Budget: %.1f min total; image phase capped at %.1f min (%.1f min reserved for depth; "
                      "backlog: %d panos)"
                      % (max_runtime_minutes, image_max_runtime, min_depth_runtime, depth_backlog))
                if image_max_runtime == 0.0 and max_runtime_minutes > 0:
                    # Loud on stdout because cron mails it: without this, a zero-image night reads like ordinary
                    # budget exhaustion and a misconfigured fleet would silently stop downloading images.
                    print("WARNING: --min-depth-runtime (%g) >= --max-runtime (%g); NO images will be downloaded "
                          "this run" % (min_depth_runtime, max_runtime_minutes))
            else:
                print("Budget: no unresolved depth work; image phase gets the full %.1f min"
                      % (max_runtime_minutes,))

        # There is no XML metadata phase (that endpoint died in 2022; depth now comes from streetlevel below),
        # but its log.csv columns are stubbed with the values every production run has always written so the
        # positional format parsed by scraper-log-analyzer doesn't shift. Deliberately the image
        # list's length, which is what this counted before depth stopped honouring --all-panos.
        xml_res = (0, 0, len(image_pano_infos), len(image_pano_infos))
        xml_end_monotonic = time.monotonic()
        fields += [xml_res[0], xml_res[1], xml_res[2], xml_res[3],
                   _duration_minutes(run_start_monotonic, xml_end_monotonic)]

        # The budget arguments are passed by keyword deliberately: several changes have rewritten these call
        # sites, and a positional resolution can put a datetime where a monotonic float belongs — a TypeError
        # that only fires when --max-runtime is set, i.e. in the nightly cron and never in the suite.
        if store_settings is not None:
            im_res = pull_panos_from_store(storage_location, image_pano_infos, store_settings,
                                           run_start_monotonic=run_start_monotonic,
                                           max_runtime_minutes=image_max_runtime,
                                           tripped_sources=tripped_sources,
                                           stop_reasons=stop_reasons,
                                           image_stats=image_stats)
        else:
            im_res = download_panorama_images(storage_location, image_pano_infos,
                                              run_start_monotonic=run_start_monotonic,
                                              max_runtime_minutes=image_max_runtime,
                                              tripped_sources=tripped_sources,
                                              stop_reasons=stop_reasons,
                                              block_latch_path=depth_block_latch,
                                              pace_state_path=depth_pace_state,
                                              image_stats=image_stats)
        im_end_monotonic = time.monotonic()
        if im_res is None:
            # The image ledger was unusable and the phase sat the run out (#203). Fields 7-11 stay blank - "the
            # phase never finished", which log_analyzer's rule 5 reports - and never zeros, which would claim an
            # image corpus of 0 and a drop in prior failures. Field 12 is still the phase's duration (it did
            # end, at once); field 20 stays blank because the phase never set image_stats; and the depth phase
            # still runs below, since its ledger is a different file.
            im_res = ('',) * 5
        fields += [im_res[0], im_res[1], im_res[2], im_res[3], im_res[4],
                   _duration_minutes(xml_end_monotonic, im_end_monotonic)]

        # The depth phase runs after the image phase and ends at the shared --max-runtime, so it gets the
        # reserved tail (when one was taken) plus whatever slack the image phase left. It iterates the full
        # pano list — not the pano_id_log.csv-gated image loop, and not narrowed by --all-panos — which is what
        # backfills depth for panos downloaded in earlier runs and for panos nobody has labelled.
        if store_settings is not None:
            # Store mode never contacts Google (#30). A session failure in the image pass already tripped the
            # run; the depth pass would only fail the same way, so it is not attempted.
            if with_depth and store_sftp.STORE_SOURCE_NAME not in tripped_sources:
                depth_res = pull_depth_from_store(storage_location, gsv_panos, store_settings,
                                                  run_start_monotonic=run_start_monotonic,
                                                  max_runtime_minutes=max_runtime_minutes,
                                                  tripped_sources=tripped_sources,
                                                  stop_reasons=stop_reasons)
            else:
                depth_res = (0, 0, 0, 0)
        elif skip_depth:
            depth_res = (0, 0, 0, 0)
        else:
            depth_res = gsv.download_depth_maps(storage_location, gsv_panos,
                                                run_start_monotonic=run_start_monotonic,
                                                max_runtime_minutes=max_runtime_minutes,
                                                max_requests=max_depth_requests,
                                                block_latch_path=depth_block_latch,
                                                pace_state_path=depth_pace_state,
                                                stop_reasons=stop_reasons)
        depth_end_monotonic = time.monotonic()
        fields += [depth_res[0], depth_res[1], depth_res[2], depth_res[3],
                   _duration_minutes(im_end_monotonic, depth_end_monotonic)]

        fields.append(_duration_minutes(run_start_monotonic, depth_end_monotonic))
    finally:
        # Whatever the phases managed to record, then blanks up to the corpus-size field, then the corpus size
        # itself, then the image phase's raised count. On a completed run the padding is empty; on a crashed one
        # it is the unfinished phases.
        fields += [''] * (DEPTH_ELIGIBLE_FIELD - 1 - len(fields))
        fields.append('' if depth_eligible is None else depth_eligible)
        fields.append(image_stats.get('raised', ''))
        write_log_csv_row(storage_location, fields)
    return tripped_sources


def _store_has_history(storage_location):
    """Whether this store has scraped before: either ledger holds at least one row past its header.

    Reads at most two lines of each. A header alone is what any run leaves behind - the image phase creates
    pano_id_log.csv with one even over an empty list - so it is not history. An unreadable ledger is not
    evidence either way and reads as no history: the depth phase reports an unusable ledger itself.

    Both are read as UTF-8 with bad bytes replaced (#189): with the platform default, one undecodable byte in
    either ledger's first two lines raised UnicodeDecodeError - a ValueError, past the OSError arm - out of the
    empty-list path, and the run exited 1 instead of answering. A replaced byte still reads as a row, i.e. history.
    """
    for name in ('pano_id_log.csv', gsv.DEPTH_LOG_FILENAME):
        try:
            with open(os.path.join(storage_location, name), newline='', encoding='utf-8', errors='replace') as f:
                f.readline()
                if f.readline().strip():
                    return True
        except OSError:
            continue
    return False


def _records_lacking(pano_infos, keys):
    """(records lacking any of `keys`, {key: records lacking it}) - a missing KEY, never a blank value."""
    missing = {key: 0 for key in keys}
    lacking = 0
    for record in pano_infos:
        absent = [key for key in keys if key not in record]
        lacking += bool(absent)
        for key in absent:
            missing[key] += 1
    return lacking, missing


def _intake_schema_drift(pano_infos):
    """A description of the schema drift in the fetched pano list, or None if it has none (D8, #161).

    Drift is INTAKE_SCHEMA_MIN_FRACTION or more of the records lacking any INTAKE_REQUIRED_KEYS key, counted
    per record, not per key. A key present with a blank (None) value is not drift (the -c intake's shape; the
    webserver omits the key instead). An empty list is not drift either - it has no schema to have moved, and
    `pano-list-empty` covers it. The frame keys are not drift since #184: see _intake_frame_gap.

    Example::

        >>> _intake_schema_drift([{'pano_id': 'a', 'kind': 'gsv'}])
        '1 of 1 records lack a required key (source: 1)'
    """
    if not pano_infos:
        return None
    lacking, missing = _records_lacking(pano_infos, INTAKE_REQUIRED_KEYS)
    if lacking < INTAKE_SCHEMA_MIN_FRACTION * len(pano_infos):
        return None
    return "%d of %d records lack a required key (%s)" % (
        lacking, len(pano_infos), ', '.join('%s: %d' % (k, n) for k, n in missing.items() if n))


def _intake_frame_gap(pano_infos):
    """A description of a list-wide gap in the frame keys, or None (#184) - reported, never a stop.

    The same fraction and the same missing-key rule as _intake_schema_drift, over INTAKE_FRAME_KEYS. A few
    dimensionless records (seattle's 106) are per-pano facts, counted by the image phase instead.

    Example::

        >>> _intake_frame_gap([{'pano_id': 'a', 'source': 'gsv'}])
        '1 of 1 records carry no width/height (width: 1, height: 1)'
    """
    if not pano_infos:
        return None
    lacking, missing = _records_lacking(pano_infos, INTAKE_FRAME_KEYS)
    if lacking < INTAKE_SCHEMA_MIN_FRACTION * len(pano_infos):
        return None
    return "%d of %d records carry no width/height (%s)" % (
        lacking, len(pano_infos), ', '.join('%s: %d' % (k, n) for k, n in missing.items() if n))


def _write_run_summary(path, stop_reasons):
    """Write the queue's run summary, or warn and carry on.

    Evidence, not cargo - the same trade configure_logging makes. scrape_queue falls back to its old
    elapsed-time heuristic when no summary arrives, so a temp file that could not be written costs one
    imprecise re-run decision; raising here would cost the whole night's scrape.

    `conditions` is always present, empty or not (#161): what the queue books against the night is read
    from here, and an empty list written by a runner that checked is a different fact from an older runner
    that never wrote the key. Copied rather than set on the caller's dict, which is the run's own record.
    """
    payload = dict(stop_reasons)
    payload.setdefault('conditions', [])
    try:
        with open(path, 'w') as f:
            json.dump(payload, f, allow_nan=False)
    except OSError as e:
        logging.warning("Could not write the run summary to %s (%s)", path, e)
        print("WARNING: could not write the run summary to %s (%s)" % (path, e))


def run(sidewalk_server_fqdn, storage_location, pano_metadata_csv=None, all_panos=False, skip_depth=False,
        max_runtime_minutes=None, min_depth_runtime=0.0, max_depth_requests=None, depth_block_latch=None,
        depth_pace_state=None, run_summary_path=None, store_settings=None, with_depth=False):
    """Fetch the pano list, narrow it, and run the scrape - the whole job, minus process-level setup.

    main() owns argv parsing, directory creation, logging, and signal handling; this seam takes plain
    arguments (defaults mirror the flags') so tests can drive the real fetch -> filter -> phase orchestration
    in-process (#52.1).

    @param store_settings A store_sftp.StoreSettings for store mode (#30); None (the default) scrapes the
        imagery providers as always.
    @return run_scraper_and_log_results' set of breaker-tripped sources, which main() turns into its exit
        code (#113).
    """
    # Seeded here rather than inside run_scraper_and_log_results, so a crash in the pano-list fetch below
    # still leaves the queue a summary saying no phase stopped on a budget - which is true, and is what
    # keeps a webserver outage from reading as "this city has a backlog" on elapsed time alone.
    stop_reasons = {'image_stop': None, 'depth_stop': None}
    # #74: the GSV image phase reads and writes the same host state as the depth phase (latch; pace forfeit on a
    # refusal), so these two arguments must move both phases' paths or they would each read a different file.
    # Set here, not in main(), and with a fresh per-run photometa memory, so an in-process caller of run() -
    # or a second main() in one interpreter - gets this run's paths and not the last run's given_up.
    gsv.image_block_latch_path, gsv.image_pace_state_path = depth_block_latch, depth_pace_state
    gsv._photometa_run = gsv._PhotometaRunMemory()
    gsv._edge_band_run = gsv._EdgeBandRunMemory()
    gsv._served_larger_run = gsv._ServedLargerRunMemory()
    try:
        return _run_phases(sidewalk_server_fqdn, storage_location, pano_metadata_csv, all_panos, skip_depth,
                           max_runtime_minutes, min_depth_runtime, max_depth_requests, depth_block_latch,
                           depth_pace_state, stop_reasons, store_settings, with_depth)
    finally:
        if run_summary_path is not None:
            _write_run_summary(run_summary_path, stop_reasons)


def _run_phases(sidewalk_server_fqdn, storage_location, pano_metadata_csv, all_panos, skip_depth,
                max_runtime_minutes, min_depth_runtime, max_depth_requests, depth_block_latch,
                depth_pace_state, stop_reasons, store_settings=None, with_depth=False):
    """run()'s body, minus the run-summary bookkeeping its finally owns."""
    if store_settings is not None:
        # The city id, never the host: connection details stay out of stdout and scrape.log (#30). Both
        # channels, because a store row in log.csv is not distinguishable from a scrape's and this line is the
        # record of which store city the run pulled - scrape.log is where that is still readable next week.
        banner = ("Store mode: pulling already-scraped panoramas for %s from the Project Sidewalk pano store "
                  "(no request goes to Google, Mapillary or Panoramax)" % store_settings.remote_city)
        logging.info("%s", banner)
        print(banner)
    # Access Project Sidewalk API to get Pano IDs for city
    print("Fetching pano-ids")

    try:
        if pano_metadata_csv is not None:
            pano_infos = fetch_pano_ids_csv(pano_metadata_csv, conditions=stop_reasons)
        else:
            pano_infos = fetch_pano_ids_from_webserver(sidewalk_server_fqdn, conditions=stop_reasons)
        # Checked on the list as served, before anything filters it: a renamed `source` would otherwise be
        # reported as an unsupported source per pano. A drifted list goes no further (below).
        schema_drift = _intake_schema_drift(pano_infos)
        frame_gap = None if schema_drift is not None else _intake_frame_gap(pano_infos)
        if schema_drift is not None:
            pano_infos = []
        # Also read before the filter: a list the FILTER emptied (a Mapillary city without its token, a source
        # this runner does not know) is the filter's condition, already noted by it, and not the server's.
        # Nor a list intake emptied of unsafe ids: that condition already says so.
        served_empty = not pano_infos and not any(
            c.get('code') == CONDITION_PANO_ID_UNSAFE for c in stop_reasons.get('conditions', ()))
        pano_infos = filter_supported_sources(pano_infos, conditions=stop_reasons,
                                              require_credentials=store_settings is None)
        image_pano_infos = select_image_panos(pano_infos, all_panos)

        if schema_drift is not None:
            # The one condition that also stops work (D8, #161): a list whose `source` key moved would drop
            # every pano as unsupported (and, before #184, a moved width/height would have ledgered every new
            # GSV pano downloaded=0 PERMANENTLY - those keys are now INTAKE_FRAME_KEYS, reported, not a stop).
            # So neither phase runs and nothing is ledgered; the log.csv row, written below once this try is
            # behind us, records a run that started and did nothing, with every phase blank.
            logging.error("Pano list schema drift: %s; required keys %s. Skipping both phases and ledgering "
                          "nothing.", schema_drift, ', '.join(INTAKE_REQUIRED_KEYS))
            print("WARNING: the pano list's schema has moved - %s. Neither phase ran and nothing was ledgered; "
                  "see docs/api-fields.md for the fields the downloader requires." % (schema_drift,))
            note_condition(stop_reasons, CONDITION_PANO_SCHEMA_DRIFT, schema_drift)
        elif served_empty and _store_has_history(storage_location):
            # An empty list for a city that has scraped before is the server (or something between us and it)
            # failing, not the city emptying. The run continues - there is nothing to do and nothing to lose -
            # but the night is told (#161).
            logging.error("The pano list is empty, but this store has scraped before (%s)", storage_location)
            print("WARNING: the pano list is empty, but this store has scraped before. Check the server's "
                  "/adminapi/panos.")
            note_condition(stop_reasons, CONDITION_PANO_LIST_EMPTY,
                           'no panos served for a store with ledger history')

        # Uncomment this to test on a smaller subset of the pano_info.
        # import random
        # n = 3
        # if len(pano_infos) > n:
        #     pano_infos = random.sample(pano_infos, n)

        # In store mode without --with-depth no depth pass runs at all, so say so rather than read as if one will.
        depth_note = ' (not pulled: no --with-depth)' if store_settings is not None and not with_depth else ''
        if frame_gap is not None:
            # #184: not a stop and not a run condition - see INTAKE_FRAME_KEYS. Both channels: a renamed
            # width/height now costs one photometa request per new GSV pano and #74's frame check, and this line
            # is where that is said once rather than per pano.
            message = ("the pano list's %s. Each new GSV pano among them takes its frame from photometa (one "
                       "request); see docs/api-fields.md." % (frame_gap,))
            logging.warning("%s", message)
            print("WARNING: %s" % (message,))
        if schema_drift is None:
            print("Panos: %d supported, %d eligible for image download, %d GSV panos eligible for depth%s"
                  % (len(pano_infos), len(image_pano_infos),
                     sum(1 for p in pano_infos if p.get('source') == 'gsv'), depth_note))
            # Use pano_id list and associated info to gather panos from respective APIs
            print("Fetching Panoramas")
    except BaseException:
        # A crash before the scrape starts - a webserver outage being the single most likely nightly failure -
        # must still leave both kinds of evidence (#49): the traceback in scrape.log, and a blank-padded
        # log.csv row whose real timestamp shows a run started and produced nothing. The try runs right up to
        # the call below, whose own finally takes over: _store_has_history reads the store, so a stop in it
        # (or anywhere else between the fetch and the phases) must not be the one place a run leaves no row.
        logging.exception("Run crashed before the scrape started")
        write_log_csv_row(storage_location, [log_timestamp()])
        raise

    if schema_drift is not None:
        write_log_csv_row(storage_location, [log_timestamp()])
        return set()

    try:
        tripped_sources = run_scraper_and_log_results(
            storage_location, image_pano_infos, pano_infos, skip_depth,
            max_runtime_minutes=max_runtime_minutes,
            max_depth_requests=max_depth_requests, min_depth_runtime=min_depth_runtime,
            depth_block_latch=depth_block_latch, depth_pace_state=depth_pace_state, stop_reasons=stop_reasons,
            store_settings=store_settings, with_depth=with_depth)
    except BaseException:
        # run_scraper_and_log_results's own finally has already written the evidence row; this puts the
        # traceback - otherwise stderr-only, the exact channel that dies with the container - into scrape.log
        # too (#49).
        logging.exception("Run failed")
        raise
    return tripped_sources


def main(argv=None):
    """Process-level setup, then run(): everything a `python3 DownloadRunner.py ...` invocation does.

    Exceptions propagate (the interpreter prints the traceback and exits 1) and argparse errors exit 2,
    exactly as the pre-#52 module-scope script behaved.

    Returns 1 when an image-source breaker tripped (#113), or when this is the first run on this host to see a
    frame wider than the viewer ceiling (#121, see _width_alarm), and 0 otherwise, so either reads as a
    failed city to scrape_queue.py and reaches cron's mail-on-failure. Returned rather
    than exited, so tests can drive the whole flow in-process - the shape scrape_queue.main and
    CropRunner.main already use.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    store_settings = _resolve_store_mode(parser, args)

    if args.attempt_depth:
        print("WARNING: --attempt-depth is deprecated and ignored; depth download is now on by default "
              "(use --skip-depth to disable).")

    # min_depth_runtime > 0 implies the operator typed the flag (the default is 0), so tell them when the
    # combination they ran it in means it cannot do anything.
    if store_settings is None and args.min_depth_runtime > 0 and (args.max_runtime is None or args.skip_depth):
        print("WARNING: --min-depth-runtime has no effect %s; no time will be reserved for the depth phase."
              % ("with --skip-depth" if args.skip_depth else "without --max-runtime"))

    # Process-level policy, the same one CropRunner sets: the Mapillary display copy (#115) re-opens the
    # panorama it just wrote, and a Mapillary equirect over Pillow's 89 MP default would otherwise warn on
    # every one - or, past 2x that, raise, which _write_display_copy swallows into "no sidecar, ever" for
    # exactly the widest images. The GSV path never needs it (its raster is built in memory, not decoded).
    #
    # Kept although common.WRITE_DISPLAY_COPIES is off (2026-09-09), so this is currently the policy for a
    # path nothing takes. It is correct either way and is needed the moment the switch is flipped; removing
    # it would make re-enabling the copy a two-file change whose second file is easy to miss, and the failure
    # it prevents is silent - a warning per pano, then no sidecar on precisely the widest images.
    raise_decompression_bomb_ceiling()

    try:
        os.makedirs(args.s)
    except FileExistsError:
        pass  # the operator's folder, or a concurrent run's: its modes are theirs to set
    else:
        # Like the shard folders: other lab users can add shards, and they inherit the store's group.
        common.make_group_writable(args.s)

    # scrape.log lives on the pano store next to log.csv, NOT the CWD: cron runs this from whatever directory
    # it likes, so a relative path scatters the log - and every per-pano failure detail - somewhere nobody
    # looks (#49; it was worse under the old Docker image, where the CWD died with the container). Configured
    # once here at startup so every part of the run logs to the same file - including a crash in the pano-list
    # fetch, which happens before any phase's own code gets a chance to run.
    configure_logging(os.path.join(args.s, 'scrape.log'))

    # A stop - `systemctl stop`, a cron timeout wrapper, an operator's kill - sends SIGTERM, which CPython by
    # default dies from without running finally blocks, taking the log.csv evidence row with it (#49).
    # Translate it into a SystemExit carrying the conventional 128+15 code, so cleanup runs and the exit still
    # reads as a signal death.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    print("Starting run with pano list fetched from %s and destination path %s" % (args.d, args.s))

    sightings_before = common.ceiling_sightings()
    tripped_sources = run(sidewalk_server_fqdn=args.d, storage_location=args.s, pano_metadata_csv=args.c,
                          all_panos=args.all_panos, skip_depth=args.skip_depth,
                          max_runtime_minutes=args.max_runtime, min_depth_runtime=args.min_depth_runtime,
                          max_depth_requests=args.max_depth_requests,
                          depth_block_latch=args.depth_block_latch, depth_pace_state=args.depth_pace_state,
                          run_summary_path=args.run_summary_file, store_settings=store_settings,
                          with_depth=args.with_depth)
    width_alarm = _width_alarm(common.ceiling_sightings() - sightings_before, args.width_alarm_latch)
    return 1 if tripped_sources or width_alarm else 0


def _width_alarm(sightings, latch_path):
    """Decide whether this run is the one that fails to deliver the #121 alarm, and say so on both channels.

    The per-pano tripwire lines have already been written; this adds the one line that explains the exit code.
    Nothing when the run saw no wide frame. The count is this run's own - main() takes the difference - so a
    wide frame seen earlier in the same process is not tonight's.

    @return True when this run should exit nonzero because it is the first sighting on this host.
    """
    if not sightings:
        return False
    path = common.default_width_alarm_latch_path() if latch_path is None else latch_path
    if common.arm_width_alarm(path):
        message = ("WIDTH ALARM (#121): %d pano(s) this run are wider than the viewer ceiling of %d. Failing this "
                   "run ONCE so the alarm is delivered; later runs on this host will only warn while %s exists. "
                   "Delete it to re-arm. See docs/ops.md, 'The width tripwire'."
                   % (sightings, common.VIEWER_MAX_PANO_WIDTH, path))
        logging.error(message)
        print(message)
        return True
    message = ("%d pano(s) this run are wider than the viewer ceiling (#121); already alarmed on this host "
               "(latch %s), so not failing the run." % (sightings, path))
    logging.warning(message)
    print("WARNING: " + message)
    return False


# The depth flags store mode ignores, as (attribute, flag, default). Store mode never contacts Google, so none
# of them can do anything; each one given says so rather than being silently dropped.
_DEPTH_ONLY_FLAGS = (('skip_depth', '--skip-depth', False), ('min_depth_runtime', '--min-depth-runtime', 0.0),
                     ('max_depth_requests', '--max-depth-requests', None),
                     ('depth_block_latch', '--depth-block-latch', None),
                     ('depth_pace_state', '--depth-pace-state', None))
_SFTP_FLAGS = (('sftp_host', '--sftp-host'), ('sftp_base', '--sftp-base'), ('sftp_user', '--sftp-user'),
               ('sftp_port', '--sftp-port'), ('sftp_key', '--sftp-key'))


def _resolve_store_mode(parser, args):
    """Validate the store-mode flags (#30) and return a store_sftp.StoreSettings, or None outside store mode.

    Runs before the storage dir, scrape.log or the SIGTERM handler exist, so missing connection settings are
    a usage error (exit 2, naming the PS_SFTP_* variables) and leave nothing behind. Store mode implies
    --skip-depth; args.skip_depth is set here so every later reader agrees.
    """
    if args.from_store is None:
        if args.with_depth:
            parser.error("--with-depth pulls depth artifacts from the pano store and needs --from-store")
        for attr, flag in _SFTP_FLAGS:
            if getattr(args, attr) is not None:
                # The flag's name only - its value may be a host.
                print("WARNING: %s has no effect without --from-store" % flag)
        return None

    try:
        settings = store_sftp.resolve_settings(args.from_store, host=args.sftp_host, base=args.sftp_base,
                                               user=args.sftp_user, port=args.sftp_port, key=args.sftp_key)
        # Here, not first inside the phase: there it is a traceback after the storage dir and scrape.log exist.
        store_sftp.check_storage_path(args.s)
    except ValueError as e:
        parser.error(str(e))
    for attr, flag, default in _DEPTH_ONLY_FLAGS:
        if getattr(args, attr) != default:
            print("WARNING: %s has no effect in store mode (Google is never contacted)" % flag)
    args.skip_depth = True
    return settings


if __name__ == '__main__':
    sys.exit(main())
