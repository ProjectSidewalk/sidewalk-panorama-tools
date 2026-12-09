"""#230, and #178's measurement step: log.csv field 20 and the scrape.log raise lines after the #227 deploy.

The decision rules (the #230 plan, section 5) are the verdict functions below. They were written, tested and
pushed BEFORE the data was pulled, and the report's decision log records both times; the reducer that feeds
them follows in the same file.

Each verdict function returns a dict with `verdict`, `value` (the constant it leaves or sets) and `reasons`
(one line per set or run that decided it), so the report quotes the rule's own words.
"""

import collections
import datetime
import math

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
    compares, the set's smallest non-partial night), 'streak' (its longest known-consecutive nights at or above
    1), 'first_night', 'ended_night' (the known night below the floor directly after the streak, else None),
    'kinds'}]. `annotations` is Jon's {city: 'no remedy' | 'has a remedy'}; absent means not yet annotated.
    `our_changes` are nights a deploy, a re-admit run or a manifest edit happened.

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
        # The window.
        streak, ended, first = s['streak'], s.get('ended_night'), s.get('first_night')
        if size >= floor and streak in WINDOW_STREAKS and ended is not None:
            inside = sorted(c for c in our_changes if first <= c <= ended)
            if inside:
                window_sets.append((city, None, '%s: %d nights at or above the floor, ended %s, but our side changed '
                                    'on %s: keep' % (city, streak, ended, ', '.join(inside))))
            else:
                window_sets.append((city, streak + 1, '%s: %d nights at or above the floor, then ended %s with no '
                                    'change on our side: lengthen the window to %d' % (city, streak, ended,
                                                                                         streak + 1)))
        else:
            why = ('below the floor' if size < floor else 'did not end on a known night' if ended is None
                   else 'a streak of %d, not 7 to 9' % streak)
            window_sets.append((city, None, '%s: %s: keep' % (city, why)))
    return {'floor': _fleet(floor_sets, floor, 'a new floor'),
            'window': _fleet(window_sets, window, 'a longer window'),
            'misses': misses,
            'shared_kind_flags': {k: v for k, v in sorted(kinds_below.items()) if len(set(v)) >= 2},
            'photo_host_sets_warn': photo_host_warn,
            'annotations_needed': needed}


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
