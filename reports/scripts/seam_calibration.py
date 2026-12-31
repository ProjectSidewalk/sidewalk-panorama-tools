#!/usr/bin/env python3
"""Calibrate the open-seam limit on the real pano store (#274 post-mortem, open question 1).

A whole equirectangular pano wraps, so its first and last columns are neighbours; a pano cut short on the right
(#274's 13312x6656 corners) does not. `downloaders.common.seam_mae` measures that. This script asks whether one
limit on it separates the two on stored panos, before the downloader flags anything with it.

It never measures a seam itself: every value comes from the UNMODIFIED production sweep, `scan_black_bands.py`,
run over a symlink farm of a frozen sample. The rule it feeds is the dated entry in
reports/2026-12-30-seam-calibration.md, committed before the sample was measured.

* ``frame STORE_ROOT --worklists DIR --farm DIR --out DIR``: draw PER_CITY whole GSV panos from every city that
  is not a pilot city, once, from the #274 work-lists (`<city>.worklist.csv`: pano_id and the recorded width and
  height). Whole = the stored header is the recorded frame. Header reads only; writes sample.csv and frame.json.
* ``sweep --farm DIR --out DIR --stop-at HH:MM``: the production sweep per city, at most two at once, ledgers
  under --out.
* ``collect --out DIR --write CSV.GZ``: sample.csv joined to its ledgers.
* ``analyze [--write]``: offline, from the committed files under reports/data/2026-12-30-seam-calibration/.

Nothing is written under the store root (`edge_band_calibration.check_outputs`), and nothing is requested from
Google.

Usage:
    python3 reports/scripts/seam_calibration.py analyze            # print the artifact
    python3 reports/scripts/seam_calibration.py analyze --write    # rewrite it
"""

import argparse
import collections
import csv
import datetime
import glob
import gzip
import json
import math
import os
import random
import subprocess
import sys
import zoneinfo
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(0, REPO_ROOT)
from edge_band_calibration import build_farm, check_outputs, id_form, upper_bound  # noqa: E402
from studyfmt import num, percentile  # noqa: E402

from downloaders.common import jpeg_dimensions  # noqa: E402

DATA = os.path.join(REPO_ROOT, 'reports', 'data', '2026-12-30-seam-calibration')
ARTIFACT = DATA + '.json'
SCAN_TOOL = os.path.join(REPO_ROOT, 'scan_black_bands.py')

# --- Fixed before the run (the decision entry) -------------------------------------------------------------------
#: The limit under test. A pano is flagged when its seam MAE is over it, strictly.
CANDIDATE = 20.0
#: Quoted for comparison only; the rule reads CANDIDATE.
LIMITS = (12.6, 15.0, 18.0, 20.0, 25.0, 30.0)
PILOT_CITIES = ('columbus-oh', 'pittsburgh-pa', 'spgg')
PER_CITY = 200
SEED_PREFIX = '274-seam:'
TRUNCATED = ((13312, 6656), (16384, 8192))      # stored, recorded
READERS = 2
HEADER_THREADS = 8

SAMPLE_FIELDS = ['city', 'pano_id', 'recorded_w', 'recorded_h']
MEASURED_FIELDS = SAMPLE_FIELDS + ['width', 'height', 'bottom_band', 'right_band', 'seam_mae']


def flagged(seam, limit=CANDIDATE):
    """The comparison under test: strictly over the limit."""
    return seam > limit


# --- The draw (production host) ----------------------------------------------------------------------------------

def read_worklist(path):
    """[(pano_id, (w, h))] of the GSV panos with a recorded frame, sorted by id."""
    out = {}
    with open(path, newline='', encoding='utf-8') as f:
        for r in csv.DictReader(f):
            if id_form(r['pano_id']) == 'gsv22' and r['width'].isdigit() and r['height'].isdigit():
                out[r['pano_id']] = (int(r['width']), int(r['height']))
    return sorted(out.items())


def draw_city(city, records, store_root, taken, per_city=PER_CITY, dimensions=jpeg_dimensions):
    """(the first `per_city` whole panos of a seeded shuffle, counts of what was passed over).

    `taken` holds the ids earlier cities drew: one id can be on two cities' stores and is measured once.
    """
    records = list(records)
    random.Random(SEED_PREFIX + city).shuffle(records)
    picked, passed = [], collections.Counter()

    def stored_dims(record):
        path = os.path.join(store_root, city, record[0][:2], record[0] + '.jpg')
        return dimensions(path) if os.path.isfile(path) else 'absent'

    with ThreadPoolExecutor(HEADER_THREADS) as pool:
        for start in range(0, len(records), per_city):
            if len(picked) == per_city:
                break
            block = records[start:start + per_city]
            for (pano_id, recorded), dims in zip(block, pool.map(stored_dims, block)):
                if len(picked) == per_city:
                    break
                if pano_id in taken:
                    passed['drawn_for_an_earlier_city'] += 1
                elif dims == 'absent':
                    passed['absent'] += 1
                elif dims != recorded:
                    passed['not_the_recorded_frame'] += 1
                else:
                    picked.append((pano_id, recorded))
    return picked, dict(passed)


def frame(store_root, worklists, farm, out, per_city=PER_CITY, device_of=None):
    """Freeze the sample and build its farm. Refuses when either already exists: the draw happens once."""
    check_outputs(store_root, [farm, out], device_of)
    if os.path.exists(farm) or os.path.exists(os.path.join(out, 'sample.csv')):
        raise SystemExit('the draw already exists; refusing to draw again')
    os.makedirs(out, exist_ok=True)
    os.makedirs(farm)
    taken, rows, cities = set(), [], {}
    for path in sorted(glob.glob(os.path.join(worklists, '*.worklist.csv'))):
        city = os.path.basename(path)[:-len('.worklist.csv')]
        if city in PILOT_CITIES:
            continue
        records = read_worklist(path)
        picked, passed = draw_city(city, records, store_root, taken, per_city)
        taken.update(p for p, _ in picked)
        cities[city] = {'gsv_records': len(records), 'drawn': len(picked), 'passed_over': passed}
        rows += [(city, p, w, h) for p, (w, h) in picked]
        if picked:
            build_farm(store_root, os.path.join(farm, city), city, [p for p, _ in picked])
        print(city, cities[city], flush=True)
    with open(os.path.join(out, 'sample.csv'), 'x', newline='', encoding='utf-8') as f:
        writer = csv.writer(f, lineterminator='\n')
        writer.writerow(SAMPLE_FIELDS)
        writer.writerows(rows)
    doc = {'drawn_utc': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
           'seed_prefix': SEED_PREFIX, 'per_city': per_city, 'pilot_cities_excluded': list(PILOT_CITIES),
           'drawn': len(rows), 'cities': cities}
    with open(os.path.join(out, 'frame.json'), 'x', encoding='utf-8') as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    print('drew %d panos from %d cities' % (len(rows), sum(1 for c in cities.values() if c['drawn'])))
    return doc


def sweep(farm, out, stop_at, runner=subprocess.run, now=None):
    """The production sweep over each city's farm, READERS at a time; resumable, stops starting at `stop_at`."""
    zone = zoneinfo.ZoneInfo('America/Los_Angeles')
    hour, minute = (int(x) for x in stop_at.split(':'))

    def minutes_left():
        current = now() if now else datetime.datetime.now(zone)
        return (current.replace(hour=hour, minute=minute, second=0, microsecond=0) - current).total_seconds() / 60

    def one(city):
        left = int(minutes_left())
        if left < 3:
            return city, 'window closed'
        directory = os.path.join(out, 'ledgers', city)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, 'scan.out'), 'a', encoding='utf-8') as log:
            done = runner([sys.executable, SCAN_TOOL, os.path.join(farm, city),
                           '--ledger', os.path.join(directory, 'black_bands.csv'),
                           '--worklist', os.path.join(directory, 'worklist.csv'),
                           '--max-runtime', str(left)], stdout=log, stderr=subprocess.STDOUT)
        return city, done.returncode

    results = {}
    with ThreadPoolExecutor(READERS) as pool:
        for city, code in pool.map(one, sorted(os.listdir(farm))):
            results[city] = code
            print(city, code, flush=True)
    bad = {c: r for c, r in results.items() if r != 0}
    print('SWEEP DONE; not clean: %s' % (bad or 'none'))
    return 1 if bad else 0


def collect(out):
    """The sample joined to its ledgers; refuses a sample row with no ledger row, or a ledger row outside it."""
    with open(os.path.join(out, 'sample.csv'), newline='', encoding='utf-8') as f:
        sample = {(r['city'], r['pano_id']): r for r in csv.DictReader(f)}
    ledgers = {}
    for path in glob.glob(os.path.join(out, 'ledgers', '*', 'black_bands.csv')):
        city = os.path.basename(os.path.dirname(path))
        with open(path, newline='', encoding='utf-8') as f:
            ledgers.update({(city, r['pano_id']): r for r in csv.DictReader(f)})
    if set(sample) != set(ledgers):
        raise SystemExit('%d sampled panos have no ledger row, %d ledger rows are not in the sample'
                         % (len(set(sample) - set(ledgers)), len(set(ledgers) - set(sample))))
    return [{k: {**ledgers[key], **sample[key]}[k] for k in MEASURED_FIELDS} for key in sorted(sample)]


def write_rows(path, rows):
    with open(path, 'wb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as f:
        f.write((','.join(MEASURED_FIELDS) + '\n').encode())
        for r in rows:
            f.write((','.join(str(r[k]) for k in MEASURED_FIELDS) + '\n').encode())


# --- The reduction (offline) -------------------------------------------------------------------------------------

def load_rows(path):
    with gzip.open(path, 'rt', newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r['seam'] = float(r['seam_mae'])
        r['stored'] = (int(r['width']), int(r['height']))
        r['recorded'] = (int(r['recorded_w']), int(r['recorded_h'])) if r['recorded_w'] else None
    return rows


def label(row):
    """'truncated' (#274's pair), 'whole' (stored at the recorded frame) or 'other' (neither; never counted)."""
    if (row['stored'], row['recorded']) == TRUNCATED:
        return 'truncated'
    return 'whole' if row['stored'] == row['recorded'] else 'other'


def describe(rows):
    seams = [r['seam'] for r in rows if not math.isnan(r['seam'])]
    out = {'panos': len(rows), 'no_seam': len(rows) - len(seams)}
    if seams:
        out.update(min=num(min(seams)), median=num(percentile(seams, 0.5)), p95=num(percentile(seams, 0.95)),
                   p99=num(percentile(seams, 0.99)), max=num(max(seams)))
    return out


def at_limits(rows, count):
    """{limit: how many of `rows` satisfy count(seam, limit)}, for every quoted limit."""
    return {'%g' % limit: sum(1 for r in rows if count(r['seam'], limit)) for limit in LIMITS}


def decide(sample_rows, verdicts):
    """The pre-registered rule. `verdicts` is {(city, pano_id): 'open' | 'closed'} from looking at each flagged
    pano: open = the picture does not wrap (a correct flag), closed = it does (a false one).

    Returns (outcome, false flags): 'adopt' with none, 'owner' with any, 'unjudged' while one has no verdict.
    """
    over = [(r['city'], r['pano_id']) for r in sample_rows if flagged(r['seam'])]
    if any(key not in verdicts for key in over):
        return 'unjudged', None
    false = sum(1 for key in over if verdicts[key] == 'closed')
    return ('owner' if false else 'adopt'), false


def load_verdicts(path):
    if not os.path.exists(path):
        return {}
    with open(path, newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        if r['verdict'] not in ('open', 'closed'):
            raise ValueError('%s: %r is not a verdict' % (r['pano_id'], r['verdict']))
    return {(r['city'], r['pano_id']): r['verdict'] for r in rows}


def reduce(data=DATA):
    pilot = load_rows(os.path.join(data, 'pilot.csv.gz'))
    sample = load_rows(os.path.join(data, 'sample.csv.gz'))
    if any(label(r) != 'whole' for r in sample):
        raise ValueError('a sampled pano is not stored at its recorded frame')
    by_label = collections.defaultdict(list)
    for r in pilot:
        by_label[label(r)].append(r)
    outcome, false = decide(sample, load_verdicts(os.path.join(data, 'verdicts.csv')))
    over = sorted((r for r in sample if flagged(r['seam'])), key=lambda r: -r['seam'])
    per_city = collections.defaultdict(list)
    for r in sample:
        per_city[r['city']].append(r['seam'])
    bound = None if false is None else upper_bound(false, len(sample))
    return {
        'candidate': CANDIDATE,
        'pilot': {k: dict(describe(by_label[k]),
                          **({'missed_at': at_limits(by_label[k], lambda s, t: not flagged(s, t))}
                             if k == 'truncated' else {'flagged_at': at_limits(by_label[k], flagged)}))
                  for k in ('truncated', 'whole', 'other')},
        'pilot_by_city': {c: {k: describe([r for r in by_label[k] if r['city'] == c]) for k in ('truncated', 'whole')}
                          for c in PILOT_CITIES},
        'sample': dict(describe(sample), cities=len(per_city), flagged_at=at_limits(sample, flagged)),
        'sample_max_by_city': {c: num(max(v)) for c, v in sorted(per_city.items())},
        'flagged': [{'city': r['city'], 'pano_id': r['pano_id'], 'seam_mae': r['seam'],
                     'frame': '%dx%d' % r['stored']} for r in over],
        'decision': {'outcome': outcome, 'false_flags': false,
                     'false_flag_upper_95_per_10000': None if bound is None else num(round(1e4 * bound, 2))},
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('frame')
    p.add_argument('store_root')
    p.add_argument('--worklists', required=True)
    p.add_argument('--farm', required=True)
    p.add_argument('--out', required=True)
    p = sub.add_parser('sweep')
    p.add_argument('--farm', required=True)
    p.add_argument('--out', required=True)
    p.add_argument('--stop-at', required=True, help='HH:MM Pacific; no pano is started after it')
    p = sub.add_parser('collect')
    p.add_argument('--out', required=True)
    p.add_argument('--write', required=True)
    p = sub.add_parser('analyze')
    p.add_argument('--write', action='store_true')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == 'frame':
        frame(args.store_root, args.worklists, args.farm, args.out)
    elif args.command == 'sweep':
        return sweep(args.farm, args.out, args.stop_at)
    elif args.command == 'collect':
        write_rows(args.write, collect(args.out))
        print('wrote', args.write)
    else:
        text = json.dumps(reduce(), indent=1, allow_nan=False) + '\n'
        if args.write:
            with open(ARTIFACT, 'w', encoding='utf-8') as f:
                f.write(text)
            print('wrote', ARTIFACT)
        else:
            print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
