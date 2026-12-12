"""#230, and #178's measurement step: log.csv field 20 and the scrape.log raise lines after the #227 deploy.

The decision rules (the #230 plan, section 5) are the verdict functions below. They were written, tested and
pushed BEFORE the data was pulled, and the report's decision log records both times; the reducer that feeds
them follows in the same file.

Each verdict function returns a dict with `verdict`, `value` (the constant it leaves or sets) and `reasons`
(one line per set or run that decided it), so the report quotes the rule's own words.
"""

import argparse
import collections
import datetime
import gzip
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import field20_raisers as f20  # noqa: E402
import fleet_thresholds as ft  # noqa: E402
from studyfmt import fmt, num, percentile  # noqa: E402

REPO_ROOT = ft.REPO_ROOT
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from downloaders import gsv  # noqa: E402  (the photosphere id decode and its forms, one definition)

# The constants under test. Repeated rather than imported (reports/ never pulls production into a study's
# numbers silently); the test pins each equal to its production twin.
RULE_MIN_RAISED = 3        # log_analyzer/analyze.py STEADY_RAISE_MIN_RAISED
RULE_NIGHTS = 7            # log_analyzer/analyze.py STEADY_RAISE_NIGHTS
COUNT_FLOOR = 10           # DownloadRunner.IMAGE_NO_SUCCESS_MIN_RAISED
GATE_SECONDS = 60.0        # DownloadRunner.IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS

# The two earlier reads, as section 5 cites them. Steady sets of reports/2026-11-05-field20-fleet-raisers.md
# (each raising city's max field 20; the test pins them to that report's JSON).
EARLIER_STEADY_SET_SIZES = (276, 16, 15, 10, 4, 1, 1, 1)
# Nothing-answered runs with at least one raise: 10-06's from its JSON (the test pins them), 11-05's from that
# report's table (burnaby 10 on 10 nights, bayonne-fr 15 on 5; one id per raise in its attribution table, the
# same ids nightly).
EARLIER_QUIET_RUNS = (
    {'report': '2026-10-06', 'city': 'chicago-il', 'alarm_raised': 5, 'label': 'same-ids-nightly'},
    {'report': '2026-10-06', 'city': 'st-louis-mo', 'alarm_raised': 16, 'label': 'same-ids-nightly'},
    {'report': '2026-11-05', 'city': 'burnaby', 'alarm_raised': 10, 'label': 'same-ids-nightly'},
    {'report': '2026-11-05', 'city': 'bayonne-fr', 'alarm_raised': 15, 'label': 'same-ids-nightly'},
)

# Section 5's gate rule: the evidence bar, and the gap the geometric mean must leave on both sides.
GATE_MIN_DISTINCT_RAISERS = 10
GATE_MIN_QUIET_RUNS = 5
GATE_GAP = 1.5
# Section 5's count-floor rule: the size range of an uncaught set that can lower the floor, and the nights.
COUNT_LOWER_RANGE = (5, 9)
COUNT_LOWER_MIN_NIGHTS = 2
# Section 5's window rule: a streak of this many known-consecutive nights that ended on its own.
WINDOW_STREAKS = (7, 8, 9)

GATE_VERDICTS = ('keep', 'change', 'no-gap', 'left', 'unsettled')


def add_days(night, n):
    """A night `n` calendar days after `night` (both YYYY-MM-DD)."""
    return (datetime.date.fromisoformat(night) + datetime.timedelta(days=n)).isoformat()


def _fleet(per_set, current, what):
    """Section 5's fleet rule: keep unless a change branch holds against EVERY set.

    `per_set` is [(name, proposed value or None, reason)]. A change is adopted only when every set proposes it,
    and all propose the same value; a split is kept, and said."""
    reasons = [r for _, _, r in per_set]
    proposals = {p for _, p, _ in per_set}
    if not per_set:
        return {'verdict': 'keep', 'value': current, 'reasons': ['no set to judge %s by: keep' % what]}
    if None not in proposals and len(proposals) == 1:
        value = proposals.pop()
        return {'verdict': 'change', 'value': value, 'reasons': reasons}
    if proposals - {None}:
        reasons.append('split: %s proposed by %s but not by every set, so keep (section 5: a change must hold '
                       'against every set)' % (what, ', '.join(n for n, p, _ in per_set if p is not None)))
    return {'verdict': 'keep', 'value': current, 'reasons': reasons}


def rule11_verdict(sets, earlier_sizes=EARLIER_STEADY_SET_SIZES, annotations=None, our_changes=(),
                   floor=RULE_MIN_RAISED, window=RULE_NIGHTS):
    """Section 5, rule 11 (floor 3, window 7), over the window's steady sets.

    `sets`: [{'city', 'label' (photo-host | same-ids-nightly | varying | mixed), 'size' (field 20 the rule
    compares, the set's smallest non-partial night), 'streak' (its known-consecutive nights at 1 or more),
    'first_night', 'ended_night' (the known night after the streak, if below the floor, else None), 'kinds',
    and, on a set steady_sets reduced, 'runs_at_floor'}]. `annotations` is Jon's {city: 'no remedy' | 'has a
    remedy'}; absent means not yet annotated. `our_changes` are nights a deploy, a re-admit run or a manifest
    edit happened.

    The window rule reads `runs_at_floor` when a set carries it: [[first, last, nights, ended or None], ...],
    every run inside the set at or above the floor, each judged on its own (a post-pull correction, PR 264
    reviews 1 and 2; see the report's decision log). A set written without it, as the pre-pull tests write
    them, is one run: its `streak`, if its `size` is at or above the floor.

        >>> rule11_verdict([{'city': 's', 'label': 'photo-host', 'size': 13, 'streak': 9,
        ...                  'first_night': '2026-11-23', 'ended_night': None, 'kinds': []}])['floor']['verdict']
        'keep'
    """
    annotations = annotations or {}
    floor_sets, window_sets = [], []
    misses, kinds_below = [], collections.defaultdict(list)
    photo_host_warn, needed = [], []
    for s in sets:
        city, label, size = s['city'], s['label'], s['size']
        # The floor.
        if size < floor:
            misses.append(city)
            for kind in s.get('kinds', ()):
                kinds_below[kind].append(city)
            floor_sets.append((city, None, '%s: a %s set of %d, below the floor of %d: keep; the miss is recorded'
                               % (city, label, size, floor)))
        elif label == 'photo-host':
            photo_host_warn.append(city)
            floor_sets.append((city, None, '%s: a photo-host set of %d warns nightly; no floor separates it from the '
                               'multi-pano sets the rule exists for: keep. The remedy is a count net of photo-host '
                               'answers (a follow-up)' % (city, size)))
        elif label == 'same-ids-nightly':
            proposed = size + 1
            note = annotations.get(city)
            if note is None:
                needed.append(city)
            blockers = sorted(x for x in list(earlier_sizes) + [o['size'] for o in sets if o is not s]
                              if floor <= x < proposed)
            if note == 'no remedy' and not blockers:
                floor_sets.append((city, proposed, '%s: a same-ids-nightly set of %d with no remedy (Jon), and no '
                                   'other set in [%d, %d): raise the floor to %d' % (city, size, floor, proposed,
                                                                                 proposed)))
            else:
                why = ('not annotated "no remedy"' if note != 'no remedy'
                       else 'sets of %s lie in [%d, %d)' % (', '.join(map(str, blockers)), floor, proposed))
                floor_sets.append((city, None, '%s: a same-ids-nightly set of %d: the rule is working (%s): keep'
                                   % (city, size, why)))
        else:
            floor_sets.append((city, None, '%s: a %s set of %d: keep' % (city, label, size)))
        # The window. Section 5 counts a run's nights at or above the floor, and a set can hold several such runs:
        # each is judged, and the set proposes a longer window if any run qualifies (the longest that does, + 1,
        # which would have caught every qualifying run). Both are post-pull corrections (PR 264 reviews 1 and 2).
        if 'runs_at_floor' in s:
            runs = [(r[0], r[2], r[3]) for r in s['runs_at_floor']]
        else:
            runs = [(s.get('first_night'), s['streak'], s.get('ended_night'))] if size >= floor else []
        if not runs:
            window_sets.append((city, None, '%s: below the floor: keep' % city))
            continue
        judged = [_window_run(city, first, streak, ended, our_changes) for first, streak, ended in runs]
        proposals = [p for p, _ in judged if p is not None]
        window_sets.append((city, max(proposals) if proposals else None, '; '.join(r for _, r in judged)))
    return {'floor': _fleet(floor_sets, floor, 'a new floor'),
            'window': _fleet(window_sets, window, 'a longer window'),
            'misses': misses,
            'shared_kind_flags': {k: v for k, v in sorted(kinds_below.items()) if len(set(v)) >= 2},
            'photo_host_sets_warn': photo_host_warn,
            'annotations_needed': needed}


def _window_run(city, first, streak, ended, our_changes):
    """(proposed window or None, reason) for one run of `streak` nights at or above the floor (section 5)."""
    if streak in WINDOW_STREAKS and ended is not None:
        inside = sorted(c for c in our_changes if first <= c <= ended)
        if inside:
            return None, ('%s: %d nights at or above the floor, ended %s, but our side changed on %s: keep'
                          % (city, streak, ended, ', '.join(inside)))
        return streak + 1, ('%s: %d nights at or above the floor, then ended %s with no change on our side: '
                            'lengthen the window to %d' % (city, streak, ended, streak + 1))
    why = 'did not end on a known night' if ended is None else 'a streak of %d, not 7 to 9' % streak
    return None, '%s: %s: keep' % (city, why)


def count_floor_verdict(quiet_runs, uncaught_sets, earlier_quiet=EARLIER_QUIET_RUNS, floor=COUNT_FLOOR):
    """Section 5, the count floor (10).

    `quiet_runs`: this window's runs with nothing answered and at least one alarm raise, [{'city',
    'alarm_raised', 'label'}]; `earlier_quiet` adds the 10-06 and 11-05 reports'. `uncaught_sets`: sets caught
    by neither `images-no-success` nor rule 11, [{'city', 'smallest', 'largest', 'nights'}].
    """
    runs = list(quiet_runs) + list(earlier_quiet)
    same_ids = [r for r in runs if r['label'] == 'same-ids-nightly']
    same_ids_max = max((r['alarm_raised'] for r in same_ids), default=0)
    follow_up = sorted({r['city'] for r in quiet_runs if r['label'] == 'same-ids-nightly'
                        and r['alarm_raised'] >= floor})
    reasons = []
    if follow_up:
        reasons.append('same-ids-nightly runs at or above %d (%s): keep - raising is unreachable; the follow-up '
                       'is to set them aside' % (floor, ', '.join(follow_up)))
    per_set = []
    lo, hi = COUNT_LOWER_RANGE
    for s in uncaught_sets:
        if s['nights'] >= COUNT_LOWER_MIN_NIGHTS and lo <= s['smallest'] <= hi:
            if s['smallest'] >= 2 * same_ids_max:
                per_set.append((s['city'], s['smallest'], '%s: uncaught on %d nights at %d or more raises, at least '
                                'twice the same-ids-nightly max of %d: lower the floor to %d'
                                % (s['city'], s['nights'], s['smallest'], same_ids_max, s['smallest'])))
            else:
                per_set.append((s['city'], None, '%s: uncaught on %d nights at %d or more raises, but not twice the '
                                'same-ids-nightly max of %d: keep, recorded' % (s['city'], s['nights'],
                                                                               s['smallest'], same_ids_max)))
        else:
            per_set.append((s['city'], None, '%s: uncaught, %d night(s), smallest %d: outside the rule\'s 5-9 on 2+ '
                            'nights: keep, recorded' % (s['city'], s['nights'], s['smallest'])))
    v = _fleet(per_set, floor, 'a lower floor')
    if not per_set:
        v['reasons'] = ['no set caught by neither images-no-success nor rule 11: keep']
    v['reasons'] = reasons + v['reasons']
    v['set_aside_follow_up'] = follow_up
    v['same_ids_max'] = same_ids_max
    return v


def round_to_10(x):
    """Rounded to 10 s, halves up (section 5: 'rounded to 10 s')."""
    return float(math.floor(x / 10.0 + 0.5) * 10)


def gate_verdict(L, U, distinct_alarm_raisers, quiet_runs, gate=GATE_SECONDS):
    """Section 5, the mean-raise gate (60 s).

    L: the largest runner-equivalent mean over nothing-answered, non-outage runs (or its fallback); U: section 3
    H's blackhole figure. The evidence bar comes first; then L < gate < U keeps, L >= gate moves the gate to the
    geometric mean of L and U rounded to 10 s when that leaves 1.5x on both sides, and otherwise there is no gap.
    Anything the plan has no branch for (U at or below the gate, an unknown L or U) is 'unsettled', for Jon.
    """
    if distinct_alarm_raisers < GATE_MIN_DISTINCT_RAISERS and quiet_runs < GATE_MIN_QUIET_RUNS:
        return {'verdict': 'left', 'value': gate, 'reasons': [
            'left: the population it guards against was not observed (%d distinct alarm raisers, under %d; %d '
            'nothing-answered runs, under %d)' % (distinct_alarm_raisers, GATE_MIN_DISTINCT_RAISERS, quiet_runs,
                                                  GATE_MIN_QUIET_RUNS)]}
    if L is None or U is None:
        return {'verdict': 'unsettled', 'value': gate, 'reasons': [
            'unsettled: L is %s and U is %s; the rules need both' % (L, U)]}
    if L < gate < U:
        return {'verdict': 'keep', 'value': gate, 'margins': {'above_L': gate - L, 'below_U': U - gate},
                'reasons': ['keep: L = %.1f s < %.0f s < U = %.1f s' % (L, gate, U)]}
    if L >= gate:
        candidate = round_to_10(math.sqrt(L * U)) if L > 0 and U > 0 else None
        if candidate is not None and GATE_GAP * L <= candidate <= U / GATE_GAP:
            return {'verdict': 'change', 'value': candidate, 'reasons': [
                'change: L = %.1f s >= %.0f s; the geometric mean of L and U = %.1f s, %.0f s rounded, leaves 1.5x '
                'on both sides' % (L, gate, U, candidate)]}
        return {'verdict': 'no-gap', 'value': gate, 'reasons': [
            'no gap: L = %.1f s >= %.0f s, and no gate leaves 1.5x above L and below U = %.1f s; Jon chooses which '
            'failure to accept' % (L, gate, U)]}
    return {'verdict': 'unsettled', 'value': gate, 'reasons': [
        'unsettled: U = %.1f s is not above the gate of %.0f s, a case the rules do not cover' % (U, gate)]}


def closes_178(count, gate):
    """Section 8 with decision 5 (provisional): #178 closes when both threshold verdicts are keep or change, and
    when the gate is left for want of a population; it stays open ('Part of #178') when the gate has no gap, or
    when the gate fell outside the rules."""
    if gate in ('no-gap', 'unsettled'):
        return {'closes': False, 'reason': 'the gate is %s' % gate}
    if gate == 'left':
        return {'closes': True, 'reason': 'decision 5 (provisional): no alarm-raise population, so close'}
    return {'closes': count in ('keep', 'change') and gate in ('keep', 'change'),
            'reason': 'count floor %s, gate %s' % (count, gate)}


# =============================================================================================== the reducer
#
#   # 1. On any host that sees the store as a directory, stream the run logs off it (read-only, nothing written
#   #    there; see fleet_logs_pull.sh), decode into <raw-dir>:
#   ssh <host> 'bash -s -- <store-root>' < reports/scripts/fleet_logs_pull.sh > payload.txt
#   # 2. Pack them with the 10-06 report's packer under this pull's prefix (redacts any Mapillary token):
#   python reports/scripts/fleet_thresholds.py pack <raw-dir> --prefix 2026-12-08- --since 2026-11-05 --no-dc-ledger
#   # 3. Reduce the committed extracts (makes no request, reads nothing but reports/data/):
#   python reports/scripts/field20_post_deploy.py [--write]
#
# Every city and every line of the extracts is swept; nothing is sampled. Definitions (section 2 of the plan):
#
# * A NIGHT is the stamp's own clock minus 12 h (field20_raisers.night_of). The analyzer groups by UTC date;
#   the script computes rule 11 on both clocks, and the test runs the real analyzer on the UTC one.
# * The CODE ERA and the HOST of a row go by its instant, not its night: a row stamped 2026-11-24 01:30 would be
#   night 11-23 on the new host's code. (No row does: the cutover's daytime rows are stamped in the 14:00 hour,
#   night 11-24.)
# * A night's field 20 is the max of its passes; a night with no row, only blank field 20s, or only 19-field
#   rows is UNKNOWN, by kind, never 0.
# * A city-night is PARTIAL when every pass of it paired with a run that stopped on max-runtime; a pass that did
#   not pair is not known to be partial.

DATA_DIR = ft.DATA_DIR
PREFIX = '2026-12-08-'
FILES = ft.extract_names(PREFIX)
RESULT_FILE = PREFIX + 'field20-post-deploy.json'

# The span is contiguous with the 2026-11-05 extract; the pack keeps rows dated 2026-11-05 on, which lets in
# the after-midnight pass of night 11-04, dropped here.
FIRST_NIGHT = '2026-11-05'
# The decision window (decision 2, provisional); earlier nights are context.
DECISION_FROM = '2026-11-18'
# Code eras by instant (section 0). The box left eb9bbc6 on 11-15 (#227 and #229 already in it, first nights
# derived below); 8477b32 from 11-18 (no run on 11-16 or 11-17); deee721 on the new host from the 11-24 cutover
# run; the code of 12-07 is not recorded (no run 12-02 to 12-06).
ERAS = (('to-11-15', None), ('8477b32', '2026-11-16 12:00:00-08:00'), ('deee721', '2026-11-24 00:00:00-08:00'),
        ('unrecorded', '2026-12-02 12:00:00-08:00'))
NEW_HOST_FROM = '2026-11-24 00:00:00-08:00'
# Section 3 H: the nights every city's pano-list request failed.
BLACKHOLE_NIGHTS = ('2026-11-21', '2026-11-22')
# Nights a change on our side happened (section 5's window rule): the 8477b32 deploy's first night, the
# cutover (its daytime rows are stamped 11-24 in the 14:00 hour, so night 11-24, the new host's first night),
# and 12-07 (manifest at 62 cities, code unrecorded). Re-admit runs in the window are not recorded.
OUR_CHANGES = ('2026-11-18', '2026-11-24', '2026-12-07')
# Jon's dated annotations of the decision window's steady sets: {city: ('no remedy' | 'has a remedy', date)}.
# TODO(Jon): none yet - the report carries a placeholder for each set that needs one.
JON_ANNOTATIONS = {}

STEADY_MIN_NIGHTS = 7
FLOOR_SWEEP = (1, 2, 3, 4, 5, 10, 16, 17)
WINDOW_SWEEP = (3, 5, 7, 9)
COUNT_SWEEP = (1, 2, 3, 5, 10, 16, 17)
GATE_SWEEP = (30.0, 60.0, 90.0, 120.0, 180.0, 210.0)

_HOST_ANSWER_RE = re.compile(r'photo host answered (\d{3}), not 200')
_BODY_RES = (re.compile(r'the photo host answered 200 with'),
             re.compile(r'the photo host body (?:is not a readable JPEG|does not decode)'))
_URL_RE = re.compile(r'https?://\S+')
_CAOS_RE = re.compile(r'CAoS[A-Za-z0-9_.-]*')
_PHOTO_ID_RE = re.compile(r'\b(?:AF1Qip|CIHM|CIAB)[A-Za-z0-9_-]+')
_FAILED_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \w+ (\S+): failed \(exit \S+\) in ([\d.]+) min')
# A city's `starting` line, or its result line (`<city>: <status> (exit N) in X min`, the only shape
# scrape_queue writes after a city's run), for the stamp timing in blackhole().
_STAMP_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d+) \w+ (\S+): '
                       r'(starting|(\S+) \(exit \S+\) in [\d.]+ min)')


def _instant(ts):
    t = datetime.datetime.fromisoformat(ts.strip())
    return t if t.tzinfo is not None else t.replace(tzinfo=datetime.timezone.utc)


def era_of(ts):
    """The code era a log.csv row ran under, by its instant (ERAS)."""
    at = _instant(ts)
    era = ERAS[0][0]
    for label, start in ERAS[1:]:
        if at >= _instant(start):
            era = label
    return era


def host_of(ts):
    """'old' (the 22.04 box) or 'new' (the 24.04 box from the 2026-11-24 cutover), by the row's instant."""
    return 'new' if _instant(ts) >= _instant(NEW_HOST_FROM) else 'old'


def city_nights(rows, stops=None):
    """{night: {...}} for one city's rows. `stops` maps a row's index to its paired run's stop (absent: unpaired).

    'raised' is the max field 20 of the night's passes, None when unknown, and 'unknown' then says which kind.
    """
    stops = stops or {}
    nights = {}
    for i, r in enumerate(rows):
        fields = r['fields']
        n = nights.setdefault(f20.night_of(r['ts']), {'raised': None, 'downloaded': None, 'rows': 0, 'has20': False,
                                                       'eras': set(), 'hosts': set(), 'stops': [], 'unpaired': 0})
        n['rows'] += 1
        n['eras'].add(era_of(r['ts']))
        n['hosts'].add(host_of(r['ts']))
        if i in stops:
            n['stops'].append(stops[i])
        else:
            n['unpaired'] += 1
        if len(fields) > f20.FIELD20_INDEX:
            n['has20'] = True
            value = f20.int_or_none(fields[f20.FIELD20_INDEX])
            if value is not None:
                n['raised'] = value if n['raised'] is None else max(n['raised'], value)
        success, fallback = f20.int_or_none(fields[6]), f20.int_or_none(fields[7])
        if success is not None and fallback is not None:
            n['downloaded'] = (n['downloaded'] or 0) + success + fallback
    for n in nights.values():
        n['partial'] = n['unpaired'] == 0 and bool(n['stops']) and all(s == 'max-runtime' for s in n['stops'])
        n['partial_unknown'] = n['unpaired'] > 0
        n['unknown'] = None if n['raised'] is not None else ('blank field 20' if n['has20'] else '19-field row')
        n['eras'], n['hosts'] = sorted(n['eras']), sorted(n['hosts'])
        del n['stops']
    return nights


def unknown_nights(nights, days):
    """The calendar nights of `days` with no field 20, in the three kinds of section 2."""
    out = {'no run': [], 'blank field 20': [], '19-field row': []}
    for d in days:
        if d not in nights:
            out['no run'].append(d)
        elif nights[d]['raised'] is None:
            out[nights[d]['unknown']].append(d)
    return out


def streaks(nights, days, floor):
    """[(first, last, length, ended_night)]: maximal runs of known nights at or above `floor` in `days`.
    ended_night is the known night directly after, below the floor; None when that night is unknown or past the
    window's end - an unknown night proves nothing."""
    out, start, length = [], None, 0
    for i, d in enumerate(days + [None]):
        value = None if d is None else nights.get(d, {}).get('raised')
        if value is not None and value >= floor:
            start = d if length == 0 else start
            length += 1
            continue
        if length:
            out.append((start, days[i - 1], length, d if value is not None else None))
        length = 0
    return out


def steady_sets(nights, days, attribution, floor=RULE_MIN_RAISED):
    """Section 3 C: field 20 >= 1 on STEADY_MIN_NIGHTS or more known-consecutive nights, labelled mechanically.

    Each set also carries section 5's window inputs, taken at the rule's floor, not at 1: `runs_at_floor`, every
    run inside the set at or above `floor`, as [first, last, nights, ended], where ended is the known night below
    the floor directly after the run, else None. A set that falls from 13 to 2 has ended for the rule though it
    is still a set, and one set can hold two such runs (PR 264 reviews 1 and 2).

    `attribution` is {night: {'ids', 'photo_host', 'other', 'attributed', 'kinds'?}} from the paired runs.
    photo-host: every raise a photo-host answer; same-ids-nightly / varying: no photo-host answer, and the
    other ids the same (or not) on every non-partial night; mixed: both; unattributed: no night of it paired.
    """
    out = []
    at_floor = streaks(nights, days, floor)
    for first, last, length, ended in streaks(nights, days, 1):
        if length < STEADY_MIN_NIGHTS:
            continue
        # An at-floor run is at 1 or more too, so it lies wholly inside one set; this picks this set's.
        runs_at_floor = [list(x) for x in at_floor if first <= x[0] and x[1] <= last]
        span = days[days.index(first):days.index(last) + 1]
        full = [d for d in span if not nights[d].get('partial')]
        size_nights = full or span
        attributed = [d for d in span if attribution.get(d, {}).get('attributed')]
        ph = sum(attribution[d]['photo_host'] for d in attributed)
        other = sum(attribution[d]['other'] for d in attributed)
        if not attributed:
            label = 'unattributed'
        elif other == 0:
            label = 'photo-host'
        elif ph == 0:
            id_sets = [frozenset(attribution[d]['ids']) for d in attributed if d in full]
            label = 'same-ids-nightly' if len(set(id_sets)) <= 1 else 'varying'
        else:
            label = 'mixed'
        kinds = sorted({k for d in attributed for k in attribution[d].get('kinds', ())})
        out.append({'first_night': first, 'last_night': last, 'streak': length, 'ended_night': ended,
                    'size': min(nights[d]['raised'] for d in size_nights),
                    'max': max(nights[d]['raised'] for d in span), 'partial_nights': len(span) - len(full),
                    'nights_attributed': len(attributed), 'photo_host_lines': ph, 'other_lines': other,
                    'label': label, 'kinds': kinds, 'runs_at_floor': runs_at_floor})
    return out


def error_text(line):
    """A raise line's error text, without the `(after S s)` suffix."""
    return ft.AFTER_RE.sub('', line).split(' due to error ', 1)[-1]


def is_photo_host_line(line):
    """Whether a raise line is a photo-host answer, gsv.is_photo_host_answer read off the line's text: a 4xx from
    the photo host (PhotosphereHostError) or a 200 with an unusable body (PhotosphereBodyError). An interstitial
    landing, a 5xx, a timeout or a cbk raise is not. The test holds this to gsv's predicate at every raise site."""
    text = error_text(line)
    m = _HOST_ANSWER_RE.search(text)
    if m:
        return 400 <= int(m.group(1)) < 500
    return any(rx.search(text) for rx in _BODY_RES)


def is_outage_line(line):
    """Section 3 H's outage raise: `Max retries exceeded` with a connect or read timeout."""
    return 'Max retries exceeded' in line and ('ConnectTimeout' in line or 'ReadTimeout' in line)


def fold_kind(line, pano_id):
    """A raise's kind: its error text with the pano id, URLs, Panoramax ids and photo ids replaced by
    placeholders, then digits folded - except an HTTP status (`answered 404, not 200`), which is the kind."""
    if 'refused by Google' in line:
        return 'refused by Google (push-back)'
    text = error_text(line).replace(pano_id, '<pano>')
    text = _URL_RE.sub('<url>', text)
    text = f20.UUID_RE.sub('<uuid>', text)
    text = _CAOS_RE.sub('<pano>', text)
    text = _PHOTO_ID_RE.sub('<photo>', text)
    text = re.sub(r'(?<!answered )(?<!not )\b\d+(?:\.\d+)?\b', 'N', text)
    return text[:120]


def pano_form(pano_id):
    """'CAoS <form>' for a photosphere id that decodes (gsv.photosphere_form), 'CAoS undecodable', or 'other'."""
    if not pano_id.startswith('CAoS'):
        return 'other'
    photo_id = gsv.photosphere_photo_id(pano_id)
    return 'CAoS undecodable' if photo_id is None else 'CAoS ' + gsv.photosphere_form(photo_id)


def seconds_summary(values):
    """n, median, p90, p99, max of per-raise seconds; p90 is undefined below n = 10 and p99 below n = 100."""
    values = sorted(values)
    n = len(values)
    return {'n': n, 'median': num(percentile(values, 0.5)) if n else None,
            'p90': num(percentile(values, 0.9)) if n >= 10 else None,
            'p99': num(percentile(values, 0.99)) if n >= 100 else None,
            'max': num(values[-1]) if n else None}


def blackhole(queue_lines, nights=BLACKHOLE_NIGHTS):
    """Section 3 H: U is the smallest per-city `failed ... in X min` on the named nights, in seconds.

    That figure has the log line's 0.1 min resolution, so the same runs are also timed from the lines' own
    stamps, each `failed` less the same city's `starting` before it (`stamp_*`, PR 264 review 1).
    """
    durations, stamped = [], []
    cities = set()
    started = {}
    for line in queue_lines:
        s = _STAMP_RE.match(line)
        if s:
            at = (datetime.datetime.strptime(s.group(1), '%Y-%m-%d %H:%M:%S')
                  + datetime.timedelta(seconds=float('0.' + s.group(2))))
            if s.group(4) == 'starting':
                started[s.group(3)] = at
                continue
            # A result line ends the city's run whatever its status, so a start never outlives its own run.
            start = started.pop(s.group(3), None)
            if s.group(5) == 'failed' and start is not None and f20.queue_night_of(s.group(1)) in nights:
                stamped.append((at - start).total_seconds())
        m = _FAILED_RE.match(line)
        if m and f20.queue_night_of(m.group(1)) in nights:
            durations.append(float(m.group(3)) * 60.0)
            cities.add(m.group(2))
    return {'nights': list(nights), 'lines': len(durations), 'cities': len(cities),
            'U_seconds': num(min(durations)) if durations else None,
            'mean_seconds': num(sum(durations) / len(durations)) if durations else None,
            'max_seconds': num(max(durations)) if durations else None,
            'stamp_runs': len(stamped), 'stamp_min_seconds': num(min(stamped)) if stamped else None,
            'stamp_max_seconds': num(max(stamped)) if stamped else None}


def runner_line_agrees(run, raised, photo_host):
    """Section 3 F's second check, on a run with the runner's `all N attempted panos raised` line: N is raised
    less the photo-host answers when the line says some were set aside, and raised otherwise."""
    n, aside = run['no_success_line'], run.get('no_success_set_aside', 0)
    return n == (raised - photo_host if aside else raised)


def _utc_fire_dates(rows, floor=RULE_MIN_RAISED, window=RULE_NIGHTS):
    """The UTC dates on which the analyzer's rule 11 fires when its frame is cut at that date: field 20's max
    per UTC date, `window` calendar dates ending at the cut frame's newest date, each known and >= floor. The
    test runs the real analyze.steady_raisers on every cut and checks it says exactly these."""
    per_date = {}
    for r in rows:
        if len(r['fields']) <= f20.FIELD20_INDEX:
            per_date.setdefault(f20.utc_date_of(r['ts']), None)
            continue
        d = f20.utc_date_of(r['ts'])
        v = f20.int_or_none(r['fields'][f20.FIELD20_INDEX])
        old = per_date.get(d)
        per_date[d] = v if old is None else (old if v is None else max(old, v))
    dates = sorted(per_date)
    fired = []
    for d in dates:
        span = [add_days(d, -k) for k in range(window)]
        if all(per_date.get(x) is not None and per_date[x] >= floor for x in span):
            fired.append(d)
    return fired


def _run_record(city, run, rec, row):
    """One paired run, as section 3 F reads it."""
    ph_flags = [is_photo_host_line(ln) for ln in run['raise_lines']]
    ph = sum(ph_flags)
    raised = len(run['raise_ids'])
    alarm_seconds = [s for s, f in zip(run['raise_seconds'], ph_flags) if not f]
    logged = [s for s in alarm_seconds if s is not None]
    kinds = collections.defaultdict(lambda: {'lines': 0, 'ids': set()})
    for pano, line, flag in zip(run['raise_ids'], run['raise_lines'], ph_flags):
        k = kinds[(fold_kind(line, pano), pano_form(pano), flag)]
        k['lines'] += 1
        k['ids'].add(pano)
    out = {'city': city, 'ts': row['ts'], 'night': f20.night_of(row['ts']), 'era': era_of(row['ts']),
           'host': host_of(row['ts']), 'raised': raised, 'field20': ft.row_raised(row), 'photo_host': ph,
           'alarm_raised': raised - ph, 'answered': rec['answered'], 'successes': rec['success'] + rec['fallback'],
           'stop': rec['stop'],
           # The runner's own mean (DownloadRunner: raise_seconds over alarm raises): defined only when every
           # alarm raise logged its seconds; a line without the suffix is counted, never read as 0.
           'runner_mean_seconds': (num(sum(logged) / len(logged)) if logged and len(logged) == len(alarm_seconds)
                                   else None),
           'alarm_raises_without_seconds': len(alarm_seconds) - len(logged),
           'raises_with_seconds': sum(1 for s in run['raise_seconds'] if s is not None),
           'outage_raises': sum(1 for ln in run['raise_lines'] if is_outage_line(ln)),
           'no_success_line': run['no_success_line'],
           'runner_line_agrees': (runner_line_agrees(run, raised, ph) if run['no_success_line'] is not None
                                  else None),
           'kinds': [{'kind': k[0], 'form': k[1], 'photo_host': k[2], 'lines': v['lines'], 'distinct_panos':
                      len(v['ids'])} for k, v in sorted(kinds.items())]}
    return out, [(pano, line, flag, sec) for pano, line, flag, sec in
                 zip(run['raise_ids'], run['raise_lines'], ph_flags, run['raise_seconds'])]


def analyze(data_dir=DATA_DIR):
    rows = ft.read_log_csv(os.path.join(data_dir, FILES['log_csv']))
    scrape = ft.read_scrape_logs(os.path.join(data_dir, FILES['scrape_log']))
    with gzip.open(os.path.join(data_dir, FILES['queue_log']), 'rt', encoding='utf-8') as f:
        queue_lines = [ln.rstrip('\n') for ln in f]
    queue_ins = f20.queue_condition_nights(queue_lines, 'images-no-success')

    last = max(f20.night_of(r['ts']) for rs in rows.values() for r in rs)
    days = f20.calendar(FIRST_NIGHT, last)
    decision = [d for d in days if d >= DECISION_FROM]
    context = [d for d in days if d < DECISION_FROM]

    cities, runs_out, alignment, raises = {}, [], {}, []
    unknown_fleet = {'no run': collections.Counter(), 'blank field 20': collections.Counter(),
                     '19-field row': collections.Counter()}
    for city in sorted(set(rows) | set(scrape)):
        city_rows = rows.get(city, [])
        runs = ft.split_image_runs(scrape.get(city, []))
        pairs, mismatch = ft.align_runs(runs, city_rows)
        recs, _, n_runs, _ = ft.build_runs(city, runs, city_rows)
        stops = {idx: rec['stop'] for (_, idx), rec in zip(pairs, recs)}
        nights = {d: v for d, v in city_nights(city_rows, stops).items() if d >= FIRST_NIGHT}
        for kind, ds in unknown_nights(nights, days).items():
            unknown_fleet[kind].update(ds)

        attribution = collections.defaultdict(lambda: {'ids': set(), 'photo_host': 0, 'other': 0, 'kinds': set(),
                                                       'paired': 0})
        city_runs = []
        for (run, idx), rec in zip(pairs, recs):
            row = city_rows[idx]
            night = f20.night_of(row['ts'])
            if night < FIRST_NIGHT:
                continue
            out, per_raise = _run_record(city, run, rec, row)
            city_runs.append(out)
            a = attribution[night]
            a['paired'] += 1
            for pano, line, flag, sec in per_raise:
                if flag:
                    a['photo_host'] += 1
                else:
                    a['other'] += 1
                    a['ids'].add(pano)
                a['kinds'].add(fold_kind(line, pano))
                raises.append({'city': city, 'night': night, 'host': out['host'], 'pano': pano, 'photo_host': flag,
                               'kind': fold_kind(line, pano), 'seconds': sec, 'outage': is_outage_line(line)})
        for night, a in attribution.items():
            image_rows = sum(1 for r in city_rows if f20.night_of(r['ts']) == night and ft.image_row(r))
            a['attributed'] = a['paired'] == image_rows
        window_rows = [r for r in city_rows if f20.night_of(r['ts']) >= FIRST_NIGHT and ft.image_row(r)]
        alignment[city] = {'image_rows': len(window_rows), 'paired': len(city_runs), 'mismatch': mismatch,
                           **ft.shift_identification(runs, city_rows)}
        # Raise lines of the runs that should have paired with the window's unpaired image rows: the runs just
        # before the first pair, one per unpaired row - a separate population, never dated.
        n_unpaired = len(window_rows) - len(city_runs)
        first_pair = len(runs) - len(pairs)
        unpaired_runs = runs[max(0, first_pair - n_unpaired):first_pair] if n_unpaired > 0 else []
        alignment[city]['unpaired_run_raise_lines'] = sum(len(r['raise_ids']) for r in unpaired_runs)

        fires = [d for d in days if f20.fires(nights, d, RULE_MIN_RAISED, RULE_NIGHTS)]
        ins_nights = sorted({r['night'] for r in city_runs if r['no_success_line'] is not None}
                            | {n for n in queue_ins.get(city, []) if n >= FIRST_NIGHT})
        sets = steady_sets(nights, decision, attribution)
        context_sets = steady_sets(nights, context, attribution)
        for s in sets + context_sets:
            s['city'] = city
        cities[city] = {'nights': nights, 'fires': fires, 'ins_nights': ins_nights, 'sets': sets,
                        'context_sets': context_sets, 'utc_fires': _utc_fire_dates(
                            [r for r in city_rows if f20.night_of(r['ts']) >= FIRST_NIGHT])}
        runs_out.extend(city_runs)

    raisers = sorted(c for c, v in cities.items() if any((n['raised'] or 0) > 0 for n in v['nights'].values()))

    # A. Field 20 per city and code era.
    era_table = []
    for city in raisers:
        v = cities[city]
        for era, _ in ERAS:
            eds = [d for d in days if d in v['nights'] and era in v['nights'][d]['eras']]
            known = [d for d in eds if v['nights'][d]['raised'] is not None]
            if not eds:
                continue
            vals = {d: v['nights'][d]['raised'] for d in known}
            nonzero = [d for d in known if vals[d] > 0]
            last7 = [vals[d] for d in known[-7:]]
            era_nights = {d: v['nights'][d] for d in eds}
            longest = max((s[2] for s in streaks(era_nights, [d for d in days if eds[0] <= d <= eds[-1]],
                                                 RULE_MIN_RAISED)), default=0)
            era_table.append({
                'city': city, 'era': era, 'nights': len(eds), 'known': len(known), 'nonzero': len(nonzero),
                'partial': sum(1 for d in eds if v['nights'][d]['partial']),
                'max': max(vals.values()) if vals else None,
                'last7_min': min(last7) if last7 else None, 'last7_max': max(last7) if last7 else None,
                'longest_at_floor': longest,
                'rule_fires': sum(1 for d in v['fires'] if d in eds),
                'nonzero_with_downloads': sum(1 for d in nonzero if (v['nights'][d]['downloaded'] or 0) > 0),
                'ins_nights': sum(1 for d in v['ins_nights'] if d in eds)})

    # Derived deploy boundaries: per city, the night of the first paired run with a suffixed raise line (#229)
    # and of the first photo-host line (#227).
    boundaries = {}
    for city in sorted(cities):
        cr = [r for r in runs_out if r['city'] == city]
        suffix = [r['night'] for r in cr if r['raises_with_seconds']]
        photo = [r['night'] for r in cr if any(k['photo_host'] or 'photo host' in k['kind'] for k in r['kinds'])]
        if suffix or photo:
            boundaries[city] = {'first_suffix_night': min(suffix) if suffix else None,
                                'first_photo_host_night': min(photo) if photo else None}

    # B. Attribution in the decision window, aggregated per city over its paired runs.
    window_runs = [r for r in runs_out if r['night'] >= DECISION_FROM]
    attrib = collections.defaultdict(lambda: {'lines': 0, 'ids': set(), 'runs': set()})
    for x in raises:
        if x['night'] >= DECISION_FROM:
            a = attrib[(x['city'], x['kind'], pano_form(x['pano']), x['photo_host'])]
            a['lines'] += 1
            a['ids'].add(x['pano'])
            a['runs'].add(x['night'])
    attribution_rows = [{'city': k[0], 'kind': k[1], 'form': k[2], 'photo_host': k[3], 'lines': v['lines'],
                         'distinct_panos': len(v['ids']), 'nights': len(v['runs'])}
                        for k, v in sorted(attrib.items(), key=lambda kv: (kv[0][0], -kv[1]['lines'], kv[0][1:]))]

    # C. Steady sets.
    window_sets = [s for c in sorted(cities) for s in cities[c]['sets']]
    context_sets = [s for c in sorted(cities) for s in cities[c]['context_sets']]

    # D. Rule 11 sweep over the decision window's nights.
    sweep11 = {}
    for window in WINDOW_SWEEP:
        for floor in FLOOR_SWEEP:
            sweep11['%d|%d' % (floor, window)] = {
                'cities_ever': sorted(c for c in cities if any(f20.fires(cities[c]['nights'], d, floor, window)
                                                               for d in decision)),
                'cities_last_night': sorted(c for c in cities if f20.fires(cities[c]['nights'], last, floor, window))}

    # E. Per-raise seconds by kind and host (decision window, paired runs).
    groups = collections.defaultdict(list)
    unsuffixed = collections.Counter()
    for x in raises:
        if x['night'] < DECISION_FROM:
            continue
        kind = 'photo-host answer' if x['photo_host'] else x['kind']
        if x['seconds'] is None:
            unsuffixed[(kind, x['host'])] += 1
        else:
            groups[(kind, x['host'])].append(x['seconds'])
    seconds_rows = [dict(kind=k, host=h, unsuffixed=unsuffixed.get((k, h), 0), **seconds_summary(groups[(k, h)]))
                    for k, h in sorted(set(groups) | set(unsuffixed))]

    # F. The runs, and the two checks.
    field20_checked = [r for r in runs_out if r['field20'] is not None]
    runner_lines = [r for r in runs_out if r['no_success_line'] is not None]

    # Nothing-answered runs with an alarm raise, and their labels per city.
    quiet = [r for r in window_runs if r['answered'] == 0 and r['alarm_raised'] >= 1]
    quiet_ids = collections.defaultdict(list)
    for x in raises:
        if x['night'] >= DECISION_FROM and not x['photo_host']:
            quiet_ids[(x['city'], x['night'])].append(x['pano'])
    quiet_runs = []
    for city in sorted({r['city'] for r in quiet}):
        cq = [r for r in quiet if r['city'] == city]
        id_sets = {frozenset(quiet_ids[(city, r['night'])]) for r in cq}
        label = 'one-night' if len({r['night'] for r in cq}) < 2 else (
            'same-ids-nightly' if len(id_sets) == 1 else 'varying')
        for r in cq:
            quiet_runs.append({'city': city, 'night': r['night'], 'alarm_raised': r['alarm_raised'], 'label': label})
    uncaught = []
    for city in sorted({q['city'] for q in quiet_runs}):
        cq = [q for q in quiet_runs if q['city'] == city and q['night'] not in cities[city]['ins_nights']
              and q['night'] not in cities[city]['fires']]
        if cq:
            uncaught.append({'city': city, 'nights': len({q['night'] for q in cq}),
                             'smallest': min(q['alarm_raised'] for q in cq),
                             'largest': max(q['alarm_raised'] for q in cq)})

    # G. Sweeps of the two arms over the decision window's runs.
    count_sweep = [{'floor': fl, 'runs': sum(1 for r in window_runs if r['answered'] == 0 and r['alarm_raised'] >= fl),
                    'cities': sorted({r['city'] for r in window_runs if r['answered'] == 0
                                      and r['alarm_raised'] >= fl})} for fl in COUNT_SWEEP]

    def budget(r, gate):
        return (r['answered'] == 0 and r['stop'] == 'max-runtime' and r['alarm_raised'] >= 1
                and r['runner_mean_seconds'] is not None and r['runner_mean_seconds'] >= gate)
    gate_sweep = [{'gate_seconds': g, 'runs': sum(1 for r in window_runs if budget(r, g)),
                   'cities': sorted({r['city'] for r in window_runs if budget(r, g)})} for g in GATE_SWEEP]

    # H. The blackhole side, and L.
    hole = blackhole(queue_lines)
    outage = collections.Counter(x['city'] for x in raises if x['night'] >= DECISION_FROM and x['outage'])
    candidates = [r for r in quiet if not r['outage_raises'] and r['runner_mean_seconds'] is not None]
    L, L_source = None, None
    if candidates:
        L, L_source = max(r['runner_mean_seconds'] for r in candidates), 'largest runner-equivalent mean'
    else:
        # Ids that raise (not as a photo-host answer) on every attributed night of their city in the window.
        per_city_nights = collections.defaultdict(set)
        for r in window_runs:
            per_city_nights[r['city']].add(r['night'])
        id_nights = collections.defaultdict(set)
        id_seconds = collections.defaultdict(list)
        for x in raises:
            if x['night'] >= DECISION_FROM and not x['photo_host']:
                id_nights[(x['city'], x['pano'])].add(x['night'])
                if x['seconds'] is not None:
                    id_seconds[(x['city'], x['pano'])].append(x['seconds'])
        every = [k for k, ns in id_nights.items() if ns == per_city_nights[k[0]]]
        secs = [s for k in every for s in id_seconds[k]]
        L = num(percentile(sorted(secs), 0.9)) if len(secs) >= 10 else None
        L_source = 'p90 per-raise seconds of ids raising every night (n = %d)' % len(secs)
    distinct_alarm = len({(x['city'], x['pano']) for x in raises if x['night'] >= DECISION_FROM
                          and not x['photo_host']})
    ph_seconds = seconds_summary([x['seconds'] for x in raises if x['night'] >= DECISION_FROM and x['photo_host']
                                  and x['seconds'] is not None])

    # The verdicts.
    annotations = {c: a[0] for c, a in JON_ANNOTATIONS.items()}
    fleet_boundaries = {'first_photo_host_night': min((b['first_photo_host_night'] for b in boundaries.values()
                                                       if b['first_photo_host_night']), default=None),
                        'first_suffix_night': min((b['first_suffix_night'] for b in boundaries.values()
                                                   if b['first_suffix_night']), default=None)}
    our_changes = sorted(set(OUR_CHANGES) | {v for v in fleet_boundaries.values() if v})
    v11 = rule11_verdict(window_sets, annotations=annotations, our_changes=our_changes)
    vcount = count_floor_verdict(quiet_runs, uncaught)
    vgate = gate_verdict(L, hole['U_seconds'], distinct_alarm, len(quiet))
    close = closes_178(vcount['verdict'], vgate['verdict'])

    src_nights = sorted({d for c in cities.values() for d in c['nights']})
    return {
        'source': {'log_csv': FILES['log_csv'], 'scrape_log': FILES['scrape_log'], 'queue_log': FILES['queue_log'],
                   'first_night': FIRST_NIGHT, 'decision_from': DECISION_FROM, 'last_night': last,
                   'calendar_nights': len(days), 'decision_nights': len(decision),
                   'nights_with_rows': len(src_nights), 'cities': len(cities),
                   'scrape_lines': sum(len(v) for v in scrape.values())},
        'constants': {'STEADY_RAISE_MIN_RAISED': RULE_MIN_RAISED, 'STEADY_RAISE_NIGHTS': RULE_NIGHTS,
                      'IMAGE_NO_SUCCESS_MIN_RAISED': COUNT_FLOOR,
                      'IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS': GATE_SECONDS},
        'unknown_nights': {k: dict(sorted(v.items())) for k, v in unknown_fleet.items()},
        'raisers': raisers,
        'era_table': era_table,
        'boundaries': boundaries,
        'fleet_boundaries': fleet_boundaries,
        'our_changes': our_changes,
        'alignment': alignment,
        'alignment_summary': {
            'image_rows': sum(a['image_rows'] for a in alignment.values()),
            'paired': sum(a['paired'] for a in alignment.values()),
            'cities_with_mismatch': sorted(c for c, a in alignment.items() if a['mismatch']),
            'cities_shift1_passes_fully': sorted(c for c, a in alignment.items() if a['shift1_passes_fully']),
            'cities_with_raises_not_identified': sorted(c for c, a in alignment.items()
                                                        if not a['raise_runs_identified']),
            'unpaired_run_raise_lines': sum(a['unpaired_run_raise_lines'] for a in alignment.values())},
        'attribution': attribution_rows,
        'steady_sets': window_sets,
        'context_steady_sets': context_sets,
        'rule11': {c: {'fires': cities[c]['fires'], 'utc_fires': cities[c]['utc_fires']} for c in sorted(cities)
                   if cities[c]['fires'] or cities[c]['utc_fires']},
        'rule11_sweep': sweep11,
        'seconds': seconds_rows,
        'runs': [r for r in window_runs if r['raised']],
        'context_runs': [r for r in runs_out if r['night'] < DECISION_FROM and r['raised']],
        'checks': {'field20_runs_checked': len(field20_checked),
                   'field20_equal_raise_lines': sum(1 for r in field20_checked if r['field20'] == r['raised']),
                   'runner_lines': len(runner_lines),
                   'runner_lines_agree': sum(1 for r in runner_lines if r['runner_line_agrees'])},
        'quiet_runs': quiet_runs,
        'uncaught_sets': uncaught,
        'count_sweep': count_sweep,
        'gate_sweep': gate_sweep,
        'blackhole': hole,
        'outage_raises': dict(sorted(outage.items())),
        'L': {'seconds': L, 'source': L_source, 'distinct_alarm_raisers': distinct_alarm, 'quiet_runs': len(quiet),
              # Review 1: `quiet` needs answered == 0, so a run whose answered is unknown (no seed) is in neither
              # population; counted here so the report can say how many.
              'answered_unknown_runs': sum(1 for r in window_runs if r['answered'] is None),
              'answered_unknown_with_alarm_raise': sum(1 for r in window_runs if r['answered'] is None
                                                       and r['alarm_raised'] >= 1),
              'photo_host_seconds_stand_in': ph_seconds},
        'verdicts': {'rule11': v11, 'count_floor': vcount, 'gate': vgate, 'closes_178': close},
    }


# ============================================================================================== the tables


def _yn(flag):
    return 'yes' if flag else 'no'


def tables(result):
    """The markdown the report quotes, as one string (every non-blank line is asserted present in it)."""
    out = []
    src = result['source']
    out.append('Span: nights %s to %s (%d calendar nights; %d with a row); decision window from %s (%d nights). '
               '%d cities, %d scrape.log lines swept.' % (src['first_night'], src['last_night'], src['calendar_nights'],
                                                          src['nights_with_rows'], src['decision_from'],
                                                          src['decision_nights'], src['cities'], src['scrape_lines']))
    out.append('')
    out.append('| Night | cities with no run | cities with a blank field 20 | cities with only a 19-field row |')
    out.append('|---|---|---|---|')
    unk = result['unknown_nights']
    for night in sorted(set(unk['no run']) | set(unk['blank field 20']) | set(unk['19-field row'])):
        out.append('| %s | %d | %d | %d |' % (night, unk['no run'].get(night, 0), unk['blank field 20'].get(night, 0),
                                              unk['19-field row'].get(night, 0)))
    out.append('')
    fb = result['fleet_boundaries']
    out.append('First photo-host line (#227): night %s. First raise line with `(after S s)` (#229): night %s.'
               % (fmt(fb['first_photo_host_night']), fmt(fb['first_suffix_night'])))
    out.append('')
    out.append('| City | era | nights with a row | known | nonzero | partial | max | last 7 known (min-max) '
               '| longest streak at 3+ | rule 11 fires | nonzero nights with downloads | `images-no-success` nights |')
    out.append('|---|---|---|---|---|---|---|---|---|---|---|---|')
    for e in result['era_table']:
        out.append('| %s | %s | %d | %d | %d | %d | %s | %s-%s | %d | %d | %d | %d |' % (
            e['city'], e['era'], e['nights'], e['known'], e['nonzero'], e['partial'], fmt(e['max']),
            fmt(e['last7_min']), fmt(e['last7_max']), e['longest_at_floor'], e['rule_fires'],
            e['nonzero_with_downloads'], e['ins_nights']))
    out.append('')
    out.append('| City | raise kind | pano id form | photo-host answer | lines | distinct panos | nights |')
    out.append('|---|---|---|---|---|---|---|')
    for a in result['attribution']:
        out.append('| %s | %s | %s | %s | %d | %d | %d |' % (a['city'], a['kind'], a['form'], _yn(a['photo_host']),
                                                          a['lines'], a['distinct_panos'], a['nights']))
    out.append('')
    out.append('| Window | City | nights | first-last | ended | size (smallest non-partial night) | max | partial '
               'nights | attributed nights | label |')
    out.append('|---|---|---|---|---|---|---|---|---|---|')
    for which, sets in (('decision', result['steady_sets']), ('context', result['context_steady_sets'])):
        for s in sets:
            out.append('| %s | %s | %d | %s to %s | %s | %d | %d | %d | %d | %s |' % (
                which, s['city'], s['streak'], s['first_night'], s['last_night'], fmt(s['ended_night'], missing='no'),
                s['size'], s['max'], s['partial_nights'], s['nights_attributed'], s['label']))
    out.append('')
    out.append('| window (nights) | ' + ' | '.join('floor %d' % f for f in FLOOR_SWEEP) + ' |')
    out.append('|---|' + '---|' * len(FLOOR_SWEEP))
    for window in WINDOW_SWEEP:
        cells = [str(len(result['rule11_sweep']['%d|%d' % (f, window)]['cities_ever'])) for f in FLOOR_SWEEP]
        out.append('| %d | %s |' % (window, ' | '.join(cells)))
    out.append('')
    chosen = result['rule11_sweep']['%d|%d' % (RULE_MIN_RAISED, RULE_NIGHTS)]
    out.append('Floor %d over %d nights, in the decision window: fires at some point for %s; on the last night (%s) '
               'for %s.' % (RULE_MIN_RAISED, RULE_NIGHTS, ', '.join(chosen['cities_ever']) or 'none', src['last_night'],
                            ', '.join(chosen['cities_last_night']) or 'none'))
    out.append('')
    out.append('| City | rule 11 fires (runner nights) | rule 11 fires (UTC dates, the analyzer\'s clock) |')
    out.append('|---|---|---|')
    for city, f in result['rule11'].items():
        out.append('| %s | %s | %s |' % (city, ', '.join(f['fires']) or '-', ', '.join(f['utc_fires']) or '-'))
    out.append('')
    out.append('| Kind | host | n | median (s) | p90 (s) | p99 (s) | max (s) | lines without seconds |')
    out.append('|---|---|---|---|---|---|---|---|')
    for r in result['seconds']:
        out.append('| %s | %s | %d | %s | %s | %s | %s | %d |' % (r['kind'], r['host'], r['n'], fmt(r['median'], '.1f'),
                                                                fmt(r['p90'], '.1f'), fmt(r['p99'], '.1f'),
                                                                fmt(r['max'], '.1f'), r['unsuffixed']))
    out.append('')
    out.append('| City | night | era | host | raised (field 20) | photo-host answers | alarm raises | answered '
               '| successes | stop | runner mean (s) |')
    out.append('|---|---|---|---|---|---|---|---|---|---|---|')
    for r in result['runs']:
        out.append('| %s | %s | %s | %s | %d | %d | %d | %s | %d | %s | %s |' % (
            r['city'], r['night'], r['era'], r['host'], r['raised'], r['photo_host'], r['alarm_raised'],
            fmt(r['answered']), r['successes'], r['stop'] or 'none', fmt(r['runner_mean_seconds'], '.1f')))
    out.append('')
    c, a = result['checks'], result['alignment_summary']
    out.append('Pairing: %d of %d image rows since night %s paired with their scrape.log run; mismatches in %s. Field '
               '20 equals the run\'s raise lines on %d of %d paired runs that carry it. The runner\'s `all N attempted '
               'panos raised` line agrees with the raise lines on %d of %d runs that have it. A one-run shift also '
               'passes every pair in %d cities; raise runs not identified by the counts: %s. Raise lines in '
               'unpaired runs: %d.' % (a['paired'], a['image_rows'], src['first_night'],
                                      ', '.join(a['cities_with_mismatch']) or 'no city', c['field20_equal_raise_lines'],
                                      c['field20_runs_checked'], c['runner_lines_agree'], c['runner_lines'],
                                      len(a['cities_shift1_passes_fully']),
                                      ', '.join(a['cities_with_raises_not_identified']) or 'none',
                                      a['unpaired_run_raise_lines']))
    out.append('')
    out.append('| Count floor | runs that fire (nothing answered) | cities |')
    out.append('|---|---|---|')
    for s in result['count_sweep']:
        out.append('| %d | %d | %s |' % (s['floor'], s['runs'], ', '.join(s['cities']) or '-'))
    out.append('')
    out.append('| Gate (s) | runs that fire (nothing answered, max-runtime stop) | cities |')
    out.append('|---|---|---|')
    for s in result['gate_sweep']:
        out.append('| %s | %d | %s |' % (fmt(s['gate_seconds'], '.0f'), s['runs'], ', '.join(s['cities']) or '-'))
    out.append('')
    h, L = result['blackhole'], result['L']
    out.append('U: the smallest of %d `failed ... in X min` lines (%d cities) on nights %s is %s s (mean %s s, max '
               '%s s), at the line\'s 0.1 min resolution; timed from the lines\' own stamps, `starting` to `failed`, '
               'the same %d runs took %s to %s s. Outage raises in the decision window: %s.' % (
                   h['lines'], h['cities'], ' and '.join(h['nights']), fmt(h['U_seconds'], '.0f'),
                   fmt(h['mean_seconds'], '.1f'), fmt(h['max_seconds'], '.0f'), h['stamp_runs'],
                   fmt(h['stamp_min_seconds'], '.1f'), fmt(h['stamp_max_seconds'], '.1f'),
                   ', '.join('%s %d' % kv for kv in result['outage_raises'].items()) or 'none'))
    out.append('')
    ph = L['photo_host_seconds_stand_in']
    out.append('L: %s s (%s). Distinct (city, pano) alarm raisers in the decision window: %d; nothing-answered runs '
               'with an alarm raise: %d; runs whose answered count is unknown (in neither population): %d, %d of them '
               'with an alarm raise. Stand-in, photo-host answers: n %d, median %s s, p90 %s s, p99 %s s, max %s s.'
               % (fmt(L['seconds'], '.1f'), L['source'], L['distinct_alarm_raisers'], L['quiet_runs'],
                  L['answered_unknown_runs'], L['answered_unknown_with_alarm_raise'], ph['n'],
                  fmt(ph['median'], '.1f'), fmt(ph['p90'], '.1f'), fmt(ph['p99'], '.1f'), fmt(ph['max'], '.1f')))
    out.append('')
    v = result['verdicts']
    out.append('| Constant | verdict | value | reasons |')
    out.append('|---|---|---|---|')
    for name, d in (('rule 11 floor (`STEADY_RAISE_MIN_RAISED`)', v['rule11']['floor']),
                    ('rule 11 window (`STEADY_RAISE_NIGHTS`)', v['rule11']['window']),
                    ('count floor (`IMAGE_NO_SUCCESS_MIN_RAISED`)', v['count_floor']),
                    ('mean-raise gate (`IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS`)', v['gate'])):
        out.append('| %s | %s | %s | %s |' % (name, d['verdict'], fmt(d['value']), '; '.join(d['reasons'])))
    out.append('')
    out.append('#178 closes: %s (%s).' % (_yn(v['closes_178']['closes']), v['closes_178']['reason']))
    return '\n'.join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--data-dir', default=DATA_DIR)
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args(argv)
    result = analyze(args.data_dir)
    print(tables(result))
    if args.write:
        path = os.path.join(args.data_dir, RESULT_FILE)
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(result, f, indent=1, sort_keys=True, allow_nan=False)
            f.write('\n')
        print('wrote %s' % path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
