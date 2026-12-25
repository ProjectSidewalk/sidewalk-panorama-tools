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

The id lists are a mid-run snapshot, not labels of record. columbus-oh and cdmx were captured while the live run
was going, and a file the run swapped between the capture's last read of refetch_log.csv and its stat came out
with a blank status and a 2026-12-21 mtime. Three columbus-oh rows did; `CORRECTIONS` relabels them with what
refetch_log.csv said when they were checked, and the reduction applies it (refusing a correction whose row no
longer reads blank). A file's label is the final refetch_log.csv; both lists are to be re-captured once the live
run has finished. One pano id, 28IlhbgmzyrcaFGbjOETTw, is in two lists (a stored file in each of cdmx and
columbus-oh), so the rows are not all distinct ids; the artifact says how many are.

fleet_dry.tsv (`city, would_fetch, first to last candidate mtime`, then `DONE`) is not a separate input: the
reduction reads it only to check that it agrees with the per-city outputs, and refuses if it does not.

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
_RANGE = re.compile(r'^Stored mtimes of the \d+ candidate\(s\): (\S+ to \S+)\.')

#: Rows of the id lists that the capture raced (blank status, mtime 2026-12-21), relabelled with their
#: refetch_log.csv status as read on the host on 2026-12-21 (all three: recovered).
CORRECTIONS = {
    'columbus-oh': {
        'Ysm6MTs4K1DMJE3WhOZ-ow': 'recovered',
        'mfMFzAI1kbv-qVv0Xq11Kg': 'recovered',
        'y4G6i5qn1MPAvh_lLmsmCg': 'recovered',
    },
}

WHAT = ("refetch_panos.py --recover-truncated --dry-run (zero requests) over every city in /etc/sidewalk/cities.csv "
        "on the production host, 2026-12-17 to 2026-12-19, against a work-list of each city's /adminapi/panos GSV "
        "records (pano_id, recorded width, height). would_fetch = a stored 13312x6656 file of a pano recorded at "
        "16384x8192 (#274). pittsburgh-pa had already been run live on 2026-12-17, so its candidates read "
        "skipped_ledgered here; its live outcomes are below.")
SOURCE = ('reports/data/2026-12-21-truncated-panos/: dry-run/*.dry.out (verbatim from the production host; '
          'fleet_dry.tsv beside them is only checked against them), ids/*.truncated.csv (captured there '
          '2026-12-21, zero requests, a mid-run snapshot; three columbus-oh rows relabelled by CORRECTIONS); '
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


def read_ids(path, corrections=None):
    """One city's id list, with its `corrections` ({pano_id: status}) applied to rows that read blank."""
    with open(path, newline='', encoding='utf8') as f:
        rows = list(csv.DictReader(f))
    ids = [r['pano_id'] for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError('%s repeats a pano_id' % path)
    pending = dict(corrections or {})
    for r in rows:
        if r['pano_id'] in pending:
            if r['status']:
                raise ValueError('%s: %s already reads %r' % (path, r['pano_id'], r['status']))
            r['status'] = pending.pop(r['pano_id'])
    if pending:
        raise ValueError('%s has no row for %s' % (path, ', '.join(sorted(pending))))
    return rows


def city_ids(raw=RAW, corrections=CORRECTIONS):
    """{city: rows} for every committed id list, corrections applied."""
    out = {}
    for path in sorted(glob.glob(os.path.join(raw, 'ids', '*.truncated.csv'))):
        city = os.path.basename(path)[:-len('.truncated.csv')]
        out[city] = read_ids(path, corrections.get(city))
    unused = set(corrections) - set(out)
    if unused:
        raise ValueError('corrections for cities with no id list: %s' % ', '.join(sorted(unused)))
    return out


def reduce(raw=RAW, corrections=CORRECTIONS, live_city=LIVE_CITY):
    cities = {}
    for path in sorted(glob.glob(os.path.join(raw, 'dry-run', '*.dry.out'))):
        cities[os.path.basename(path)[:-len('.dry.out')]] = parse_dry_run(path)
    check_fleet_tsv(os.path.join(raw, 'dry-run', 'fleet_dry.tsv'), cities)
    for v in cities.values():
        del v['_range']

    lists = city_ids(raw, corrections)
    id_lists = {}
    for city, rows in lists.items():
        id_lists[city] = {'ids': len(rows),
                          'by_status': dict(sorted(collections.Counter(r['status'] or 'not_yet_fetched'
                                                                       for r in rows).items()))}
    owners = collections.defaultdict(list)
    for city, rows in lists.items():
        for r in rows:
            owners[r['pano_id']].append(city)
    id_lists_overall = {'rows': sum(len(rows) for rows in lists.values()), 'distinct_ids': len(owners),
                        'in_more_than_one_list': {p: c for p, c in sorted(owners.items()) if len(c) > 1}}

    live_rows = lists[live_city]
    outcomes = collections.Counter(r['status'] for r in live_rows)
    kept_months = collections.Counter(r['stored_mtime'][:7] for r in live_rows if r['status'] in KEPT)
    live = {live_city: {
        'as_of': '2026-12-21',
        'note': 'refetch_log.csv on the store, the 2026-12-17 pilot and run combined, as captured in '
                'ids/%s.truncated.csv' % live_city,
        'outcomes': {k: outcomes[k] for k in ('recovered', 'gone', 'mismatch')},
        'kept_mtime_months': dict(sorted(kept_months.items())),
    }}
    return {'what': WHAT, 'source': SOURCE, 'cities': cities, 'live': live, 'id_lists': id_lists,
            'id_lists_overall': id_lists_overall}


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
