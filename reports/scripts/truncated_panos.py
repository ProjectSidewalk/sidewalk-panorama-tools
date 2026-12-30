"""Reduce the #274 raw outputs to reports/data/2026-12-21-truncated-panos.json (the post-mortem's artifact).

Inputs, all committed under reports/data/2026-12-21-truncated-panos/:

* `dry-run/<city>.dry.out` - stdout of `refetch_panos.py <store>/<city> --worklist <city>.worklist.csv
  --recover-truncated --dry-run` (zero requests) for every city in the production manifest, 2026-12-17 to
  2026-12-19, and `dry-run/fleet_dry.tsv`, the sweep's own one-line-per-city summary. Copied verbatim from the
  production host's ~/recover-274/.
* `ids/<city>.truncated.csv` - `pano_id,status,stored_mtime`, captured on the host by `truncated_capture.py` at
  zero requests, once the city's live run had finished: pittsburgh-pa and spgg on 2026-12-21, columbus-oh and
  cdmx on 2026-12-30. One row per candidate; `status` is its final refetch_log.csv status and `stored_mtime` the
  stored file's UTC date at capture. A pano_id is Google's and globally unique, so the lists are safe to publish.

These are the labels of record: a row with no status, or no date, is refused, because it would mean a capture
taken while its city was still running. (Until 2026-12-30 the columbus-oh and cdmx lists were mid-run snapshots
with three rows corrected by hand; #277.) One pano id, 28IlhbgmzyrcaFGbjOETTw, is in two lists (a stored file in
each of cdmx and columbus-oh), so the rows are not all distinct ids; the artifact says how many are.

fleet_dry.tsv (`city, would_fetch, first to last candidate mtime`, then `DONE`) is not a separate input: the
reduction reads it only to check that it agrees with the per-city outputs, and refuses if it does not.

The dry-run months are the candidates' mtimes as the dry run saw them, before any live repair; the id lists'
mtimes are what the store held at capture, so a recovered file there carries its repair date. The report uses the
dry-run months for the three dry-run cities and the id list only for pittsburgh-pa, whose candidates the dry run
did not open (skipped_ledgered).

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
_RANGE = re.compile(r'^Stored mtimes of the \d+ candidate\(s\): (\S+ to \S+)\.')

#: What a live run can answer for a candidate, in the report's order.
STATUSES = ('recovered', 'gone', 'mismatch')
#: The date each city's list was captured, after its live run had finished.
CAPTURED = {'pittsburgh-pa': '2026-12-21', 'spgg': '2026-12-21', 'columbus-oh': '2026-12-30', 'cdmx': '2026-12-30'}
_DATE = re.compile(r'\d{4}-\d{2}-\d{2}\Z')

WHAT = ("refetch_panos.py --recover-truncated --dry-run (zero requests) over every city in /etc/sidewalk/cities.csv "
        "on the production host, 2026-12-17 to 2026-12-19, against a work-list of each city's /adminapi/panos GSV "
        "records (pano_id, recorded width, height). would_fetch = a stored 13312x6656 file of a pano recorded at "
        "16384x8192 (#274). pittsburgh-pa had already been run live on 2026-12-17, so its candidates read "
        "skipped_ledgered here. live = every city's final live outcomes.")
SOURCE = ('reports/data/2026-12-21-truncated-panos/: dry-run/*.dry.out (verbatim from the production host; '
          'fleet_dry.tsv beside them is only checked against them), ids/*.truncated.csv (captured there '
          'after each live run, zero requests: the final refetch_log.csv statuses); '
          'reduced by reports/scripts/truncated_panos.py')


def parse_dry_run(path):
    """{considered, outcomes, candidate_mtime_months} from one city's dry-run stdout."""
    considered, outcomes, months, mtime_range = None, {}, {}, ''
    with open(path, encoding='utf8') as f:
        for line in f:
            line = line.rstrip('\n')
            m = _CONSIDERING.match(line)
            if m:
                considered = int(m.group(1))
                continue
            m = _RANGE.match(line)
            if m:
                mtime_range = m.group(1)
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
    return {'outcomes': outcomes, 'candidate_mtime_months': months, 'considered': considered,
            '_range': mtime_range}


def check_fleet_tsv(path, cities):
    """Refuse unless fleet_dry.tsv names exactly the parsed cities, each with its would_fetch and mtime range."""
    with open(path, encoding='utf8') as f:
        lines = f.read().splitlines()
    if not lines or lines[-1] != 'DONE':
        raise ValueError('%s does not end in DONE' % path)
    seen = {}
    for line in lines[:-1]:
        city, would_fetch, mtime_range = line.split('\t')
        seen[city] = (int(would_fetch), mtime_range)
    expected = {c: (v['outcomes'].get('would_fetch', 0), v['_range']) for c, v in cities.items()}
    if seen != expected:
        bad = sorted(c for c in set(seen) | set(expected) if seen.get(c) != expected.get(c))
        raise ValueError('%s disagrees with the per-city outputs: %s' % (path, ', '.join(bad)))


def read_ids(path):
    """One city's id list: one row per candidate, each with a final status and the stored file's date."""
    with open(path, newline='', encoding='utf8') as f:
        rows = list(csv.DictReader(f))
    if len(rows) != len({r['pano_id'] for r in rows}):
        raise ValueError('%s repeats a pano_id' % path)
    for r in rows:
        if r['status'] not in STATUSES:
            raise ValueError('%s: %s has the status %r, not a final one' % (path, r['pano_id'], r['status']))
        if not _DATE.match(r['stored_mtime']):
            raise ValueError('%s: %s has no stored date (%r)' % (path, r['pano_id'], r['stored_mtime']))
    return rows


def city_ids(raw=RAW):
    """{city: rows} for every committed id list."""
    return {os.path.basename(path)[:-len('.truncated.csv')]: read_ids(path)
            for path in sorted(glob.glob(os.path.join(raw, 'ids', '*.truncated.csv')))}


def reduce(raw=RAW, captured=CAPTURED):
    cities = {}
    for path in sorted(glob.glob(os.path.join(raw, 'dry-run', '*.dry.out'))):
        cities[os.path.basename(path)[:-len('.dry.out')]] = parse_dry_run(path)
    check_fleet_tsv(os.path.join(raw, 'dry-run', 'fleet_dry.tsv'), cities)
    for v in cities.values():
        del v['_range']

    lists = city_ids(raw)
    owners = collections.defaultdict(list)
    for city, rows in lists.items():
        for r in rows:
            owners[r['pano_id']].append(city)
    id_lists_overall = {'rows': sum(len(rows) for rows in lists.values()), 'distinct_ids': len(owners),
                        'in_more_than_one_list': {p: c for p, c in sorted(owners.items()) if len(c) > 1}}

    live = {}
    for city, rows in lists.items():
        outcomes = collections.Counter(r['status'] for r in rows)
        kept_months = collections.Counter(r['stored_mtime'][:7] for r in rows if r['status'] in KEPT)
        live[city] = {'captured': captured[city], 'ids': len(rows),
                      'outcomes': {k: outcomes[k] for k in STATUSES},
                      'kept_mtime_months': dict(sorted(kept_months.items()))}
    return {'what': WHAT, 'source': SOURCE, 'cities': cities, 'live': live, 'id_lists_overall': id_lists_overall}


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
