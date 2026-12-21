"""Reduce the #274 raw outputs to reports/data/2026-12-21-truncated-panos.json (the post-mortem's artifact).

Inputs, all committed under reports/data/2026-12-21-truncated-panos/:

* `dry-run/<city>.dry.out` - stdout of `refetch_panos.py <store>/<city> --worklist <city>.worklist.csv
  --recover-truncated --dry-run` (zero requests) for every city in the production manifest, 2026-12-17 to
  2026-12-19, and `dry-run/fleet_dry.tsv`, the sweep's own one-line-per-city summary. Copied verbatim from the
  production host's ~/recover-274/.
* `ids/<city>.truncated.csv` - `pano_id,status,stored_mtime`, captured on the host on 2026-12-21 at zero
  requests: every id in the city's refetch_log.csv (the live run fetches only candidates) plus every id
  recorded 16384x8192 whose stored header was 13312x6656 at capture. `status` is the refetch_log status at
  capture, blank for a candidate not yet fetched; `stored_mtime` is the stored file's UTC date at capture. A
  pano_id is Google's and globally unique, so the lists are safe to publish.

The dry-run months are the candidates' mtimes as the dry run saw them, before any live repair; the id lists'
mtimes are what the store held on 2026-12-21, so a recovered file there carries its repair date. The report
uses the dry-run months for the three dry-run cities and the id list only for pittsburgh-pa, whose candidates
the dry run did not open (skipped_ledgered).

Usage, from the repo root:
    python3 reports/scripts/truncated_panos.py            # print what the artifact would be
    python3 reports/scripts/truncated_panos.py --write    # rewrite the committed artifact
"""

import argparse
import collections
import csv
import glob
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RAW = os.path.join(ROOT, 'reports', 'data', '2026-12-21-truncated-panos')
ARTIFACT = os.path.join(ROOT, 'reports', 'data', '2026-12-21-truncated-panos.json')

#: The city run live before the dry run; its candidates read skipped_ledgered there.
LIVE_CITY = 'pittsburgh-pa'
#: The live outcomes that leave the stored corner in place.
KEPT = ('gone', 'mismatch')

_CONSIDERING = re.compile(r'^Considering (\d+) panorama\(s\)')
_OUTCOME = re.compile(r'^  ([a-z_]+) +(\d+)$')
_MONTH = re.compile(r'^  (\d{4}-\d{2}) +(\d+)$')

WHAT = ("refetch_panos.py --recover-truncated --dry-run (zero requests) over every city in /etc/sidewalk/cities.csv "
        "on the production host, 2026-12-17 to 2026-12-19, against a work-list of each city's /adminapi/panos GSV "
        "records (pano_id, recorded width, height). would_fetch = a stored 13312x6656 file of a pano recorded at "
        "16384x8192 (#274). pittsburgh-pa had already been run live on 2026-12-17, so its candidates read "
        "skipped_ledgered here; its live outcomes are below.")
SOURCE = ('reports/data/2026-12-21-truncated-panos/: dry-run/*.dry.out and fleet_dry.tsv (verbatim from the '
          'production host), ids/*.truncated.csv (captured there 2026-12-21, zero requests); reduced by '
          'reports/scripts/truncated_panos.py')


def parse_dry_run(path):
    """{considered, outcomes, candidate_mtime_months} from one city's dry-run stdout."""
    considered, outcomes, months = None, {}, {}
    with open(path, encoding='utf8') as f:
        for line in f:
            line = line.rstrip('\n')
            m = _CONSIDERING.match(line)
            if m:
                considered = int(m.group(1))
                continue
            m = _MONTH.match(line)
            if m:
                months[m.group(1)] = int(m.group(2))
                continue
            m = _OUTCOME.match(line)
            if m:
                outcomes[m.group(1)] = int(m.group(2))
    if considered is None:
        raise ValueError('%s has no "Considering" line' % path)
    return {'outcomes': outcomes, 'candidate_mtime_months': months, 'considered': considered}


def read_ids(path):
    with open(path, newline='', encoding='utf8') as f:
        rows = list(csv.DictReader(f))
    ids = [r['pano_id'] for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError('%s repeats a pano_id' % path)
    return rows


def reduce(raw=RAW):
    cities = {}
    for path in sorted(glob.glob(os.path.join(raw, 'dry-run', '*.dry.out'))):
        cities[os.path.basename(path)[:-len('.dry.out')]] = parse_dry_run(path)

    id_lists = {}
    for path in sorted(glob.glob(os.path.join(raw, 'ids', '*.truncated.csv'))):
        city = os.path.basename(path)[:-len('.truncated.csv')]
        rows = read_ids(path)
        id_lists[city] = {'ids': len(rows),
                          'by_status': dict(sorted(collections.Counter(r['status'] or 'not_yet_fetched'
                                                                       for r in rows).items()))}

    live_rows = read_ids(os.path.join(raw, 'ids', '%s.truncated.csv' % LIVE_CITY))
    outcomes = collections.Counter(r['status'] for r in live_rows)
    kept_months = collections.Counter(r['stored_mtime'][:7] for r in live_rows if r['status'] in KEPT)
    live = {LIVE_CITY: {
        'as_of': '2026-12-21',
        'note': 'refetch_log.csv on the store, the 2026-12-17 pilot and run combined, as captured in '
                'ids/%s.truncated.csv' % LIVE_CITY,
        'outcomes': {k: outcomes[k] for k in ('recovered', 'gone', 'mismatch')},
        'kept_mtime_months': dict(sorted(kept_months.items())),
    }}
    return {'what': WHAT, 'source': SOURCE, 'cities': cities, 'live': live, 'id_lists': id_lists}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--write', action='store_true', help='rewrite %s' % os.path.relpath(ARTIFACT, ROOT))
    args = parser.parse_args(argv)
    result = reduce()
    text = json.dumps(result, indent=1, allow_nan=False) + '\n'
    if args.write:
        with open(ARTIFACT, 'w', encoding='utf8') as f:
            f.write(text)
        print('wrote %s' % ARTIFACT)
    else:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
