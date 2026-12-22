"""Timing on the review sheet (#276, commit 2): how long each card was worked on, in its own storage key.

The design is in the plan on #276 and in docs/review-sheet.md: a separate key, so no verdict path can reach the
timing and no timing save can reach a verdict; a clock credited from performance.now() with a 60 s idle limit;
sittings split on wall time; carry-over by merge (earliest first times, largest active time), never a sum.
Run under node, like the rest of the module's JavaScript (test_review_sheet.run_node).
"""
import json
import re

from test_review_sheet import MODULE_JS, run_node

# A fake clock and visibility for rsTimer, and a storage that records every write in order.
TIMER = r'''
function fakeEnv(o) {
  const env = Object.assign({perf: 0, wall: Date.parse('2026-12-21T10:00:00.000Z'), visible: true, saves: []}, o || {});
  env.timer = (extra) => rs.rsTimer(Object.assign({perf: () => env.perf, wall: () => env.wall,
    isVisible: () => env.visible, save: (m) => { env.saves.push(JSON.parse(JSON.stringify(m))); return {ok: true, value: m}; }},
    extra || {}));
  env.go = (ms) => { env.perf += ms; env.wall += ms; };
  return env;
}
function recordingStorage(init) {
  const st = fakeStorage(init);
  st.log = [];
  const set = st.setItem.bind(st);
  st.setItem = function (k, v) { this.log.push(k); return set(k, v); };
  return st;
}
const T0 = Date.parse('2026-12-21T10:00:00.000Z');
const iso = (ms) => new Date(ms).toISOString();
'''


def node(tmp_path, body):
    return run_node(tmp_path, TIMER + body)


def test_clock_credits_until_idle_and_pauses_when_hidden(tmp_path):
    """Input at 0 and a step at 90 s credit 60 s (the idle limit), not 90 and not 0; while hidden, nothing.
    Kills: no idle limit, idle measured from the last step instead of the last input, hidden time credited."""
    node(tmp_path, r'''
assert.equal(rs.RS_IDLE_MS, 60000);
let c = rs.rsClockStep(null, {perf: 0, wall: T0, visible: true, input: true, current: 'a'}).clock;
let r = rs.rsClockStep(c, {perf: 90000, wall: T0 + 90000, visible: true});
assert.deepEqual(r.credit, {id: 'a', ms: 60000, at: T0 + 60000});
// a later step past the limit credits nothing more
assert.equal(rs.rsClockStep(r.clock, {perf: 120000, wall: T0 + 120000, visible: true}).credit.ms, 0);
// steps inside the limit add up to the elapsed time, wherever they fall
let c2 = rs.rsClockStep(null, {perf: 0, wall: T0, visible: true, input: true, current: 'b'}).clock;
let total = 0;
for (const t of [10000, 25000, 40000]) { const s = rs.rsClockStep(c2, {perf: t, wall: T0 + t, visible: true}); total += s.credit.ms; c2 = s.clock; }
assert.equal(total, 40000);
// hidden from 0: nothing, however long, until it is visible again and has input
let h = rs.rsClockStep(null, {perf: 0, wall: T0, visible: true, input: true, current: 'a'}).clock;
h = rs.rsClockStep(h, {perf: 1000, wall: T0 + 1000, visible: false}).clock;   // 1 s visible credited here
const hid = rs.rsClockStep(h, {perf: 31000, wall: T0 + 31000, visible: true});
assert.equal(hid.credit.ms, 0);
// no current card: the credit has no id (the sitting only)
const n = rs.rsClockStep(rs.rsClockStep(null, {perf: 0, wall: T0, visible: true, input: true}).clock,
                         {perf: 5000, wall: T0 + 5000, visible: true});
assert.deepEqual([n.credit.id, n.credit.ms], [null, 5000]);
''')


def test_sitting_splits_on_wall_gap_without_perf_gap(tmp_path):
    """A laptop asleep for 40 min: performance.now() barely moves, the wall clock does; the next active time
    starts a new sitting. Kills: a split measured on perf, or no split at all."""
    node(tmp_path, r'''
const e = fakeEnv();
const t = e.timer();
t.current('a');
e.go(20000); t.input();
e.go(5000); t.tick();
e.wall += 40 * 60000;                 // asleep: the wall clock jumps, perf does not
e.perf += 10;
t.input();
e.go(8000); t.tick();
const s = t.mem().sittings;
assert.equal(s.length, 2);
assert.equal(s[0].start, iso(T0));
assert.equal(s[0].active_ms, 25000 + 10);     // the 10 ms of perf time before the waking input belong before it
assert.equal(s[1].active_ms, 8000);
assert.ok(Date.parse(s[1].start) - Date.parse(s[0].end) > rs.RS_SITTING_GAP_MS);
// under the gap: one sitting
const e2 = fakeEnv();
const t2 = e2.timer();
e2.go(10000); t2.input();
e2.wall += 20 * 60000; e2.perf += 10; t2.input();
e2.go(5000); t2.tick();
assert.equal(t2.mem().sittings.length, 1);
''')


def test_sitting_splits_on_reload(tmp_path):
    """A reload is a new sitting even a second later: the timer extends only sittings begun on its own load."""
    node(tmp_path, r'''
const e = fakeEnv();
const t = e.timer();
e.go(10000); t.tick();
const saved = t.flush();
e.go(1000);
const t2 = e.timer({initial: saved});
e.go(4000); t2.tick();
const s = t2.mem().sittings;
assert.deepEqual(s.map((x) => x.active_ms), [10000, 4000]);
assert.equal(s[1].start, iso(T0 + 11000));
// pure: a sitting that started before this load is never extended
const one = rs.rsSittingStep([{start: iso(T0), end: iso(T0 + 5000), active_ms: 5000}], T0 + 6000, T0 + 7000, 1000);
assert.equal(one.length, 2);
''')


def test_no_zero_ms_sitting(tmp_path):
    """A page opened and left, or hidden at once, writes no sitting; rsSittingStep adds nothing for 0 ms."""
    node(tmp_path, r'''
assert.deepEqual(rs.rsSittingStep([], T0, T0 + 5000, 0), []);
const e = fakeEnv({visible: false});
const t = e.timer();
e.go(120000); t.tick(); t.pagehide();
assert.deepEqual(t.mem().sittings, []);
assert.equal(e.saves.length, 0);                                   // nothing changed, nothing saved
const e2 = fakeEnv();
const t2 = e2.timer();
e2.go(120000); e2.go(60000); t2.tick();                             // idle from the start: 60 s, then nothing
assert.deepEqual(t2.mem().sittings.map((s) => s.active_ms), [60000]);
''')


def test_first_rated_at_survives_rerate_clear_and_undo(tmp_path):
    """first_rated_at is the first verdict's time: a re-rate, a clear and an undo move the verdict state, never
    the timing (a separate key nothing in the verdict path reads). Kills: first_rated_at overwritten on re-rate."""
    node(tmp_path, r'''
const st = fakeStorage();
const K = rs.rsStateKey('sh', 'aaaa'), TK = rs.rsTimeKey('sh', 'aaaa');
const e = fakeEnv();
const t = e.timer({save: (m) => rs.rsTimeSave(st, TK, m, null)});
let model = {state: rs.rsEmptyState(), pending: [], writable: true, saveFailed: false};
const T1 = iso(T0 + 1000), T2 = iso(T0 + 2000);
t.current('a');
model = rs.rsCommit(model, {type: 'rate', id: 'a', verdict: 'level', toggle: true}, st, K, T1);
t.rated('a', model.state.cards.a.rated_at);
model = rs.rsCommit(model, {type: 'rate', id: 'a', verdict: 'cant_tell', toggle: true}, st, K, T2);
t.rated('a', model.state.cards.a.rated_at);
model = rs.rsCommit(model, {type: 'clear', id: 'a'}, st, K, iso(T0 + 3000));
model = rs.rsCommit(model, rs.rsUndoAction({id: 'a', prev: {verdict: 'cant_tell', rated_at: T2}}), st, K, iso(T0 + 4000));
const timing = rs.rsTimeParse(st.getItem(TK));
assert.equal(timing.cards.a.first_rated_at, T1);
assert.equal(t.mem().cards.a.first_rated_at, T1);                 // this tab's own count, before any merge
assert.equal(t.flush().cards.a.first_rated_at, T1);
assert.equal(model.state.cards.a.rated_at, T2);                    // the verdict's own time is undo's business
// a stored earlier first_rated_at wins over this tab's later one (min)
assert.equal(rs.rsTimeMerge({cards: {a: {first_rated_at: T2}}}, {cards: {a: {first_rated_at: T1}}}).cards.a.first_rated_at, T1);
''')


def test_time_merge_is_idempotent_and_commutative(tmp_path):
    """merge(a, b) == merge(b, a), and merging the same value again, in either order, changes nothing: checked
    for the first times (min), active_ms and views (max), and sittings (upserted by start)."""
    node(tmp_path, r'''
const A = {bind_sha: 'b1', cards: {x: {first_shown_at: '2026-12-21T10:00:05.000Z', first_rated_at: '2026-12-21T10:01:00.000Z', active_ms: 9000, views: 2},
                                   y: {first_shown_at: '2026-12-21T10:03:00.000Z', first_rated_at: null, active_ms: 100, views: 1}},
           sittings: [{start: '2026-12-21T10:00:00.000Z', end: '2026-12-21T10:05:00.000Z', active_ms: 40000},
                      {start: '2026-12-20T09:00:00.000Z', end: '2026-12-20T09:10:00.000Z', active_ms: 70000, carried: true}]};
const B = {bind_sha: 'b1', cards: {x: {first_shown_at: '2026-12-21T10:00:01.000Z', first_rated_at: '2026-12-21T10:02:00.000Z', active_ms: 4000, views: 5},
                                   z: {first_shown_at: '2026-12-21T10:04:00.000Z', first_rated_at: '2026-12-21T10:04:30.000Z', active_ms: 30, views: 1}},
           sittings: [{start: '2026-12-21T10:00:00.000Z', end: '2026-12-21T10:07:00.000Z', active_ms: 35000},
                      {start: '2026-12-20T09:00:00.000Z', end: '2026-12-20T09:10:00.000Z', active_ms: 70000}]};
const ab = rs.rsTimeMerge(A, B), ba = rs.rsTimeMerge(B, A);
assert.deepEqual(ab, ba);
assert.equal(JSON.stringify(ab), JSON.stringify(ba));                // same bytes, so stored values compare
for (const v of [A, B]) {
  assert.deepEqual(rs.rsTimeMerge(ab, v), ab);
  assert.deepEqual(rs.rsTimeMerge(v, ab), ab);
}
assert.deepEqual(rs.rsTimeMerge(ab, ab), ab);
assert.equal(ab.cards.x.first_shown_at, '2026-12-21T10:00:01.000Z');   // min
assert.equal(ab.cards.x.first_rated_at, '2026-12-21T10:01:00.000Z');   // min
assert.deepEqual([ab.cards.x.active_ms, ab.cards.x.views], [9000, 5]);  // max, max
assert.equal(ab.cards.y.first_rated_at, null);
assert.deepEqual(ab.sittings, [
  {start: '2026-12-20T09:00:00.000Z', end: '2026-12-20T09:10:00.000Z', active_ms: 70000},   // carried in one copy only: own
  {start: '2026-12-21T10:00:00.000Z', end: '2026-12-21T10:07:00.000Z', active_ms: 40000}]);
assert.deepEqual(rs.rsTimeMerge(null, null), {bind_sha: null, cards: {}, sittings: []});
''')


def test_time_carry_takes_min_first_and_max_ms_and_flags_sittings(tmp_path):
    """Carry merges every earlier build with this bind, whatever won the verdict carry-over: the earliest
    first_shown_at and the largest active_ms even from a build whose verdict lost, a card only ever shown, a
    card whose verdict carry-over left out; a legacy-filled card brings no timing (legacy pages have none);
    another bind is ignored; carried sittings are flagged and left out of the export's own total."""
    node(tmp_path, r'''
const v1 = {bind_sha: 'B', cards: {won: {first_shown_at: '2026-12-01T00:00:00.000Z', first_rated_at: '2026-12-01T00:01:00.000Z', active_ms: 50000, views: 3},
                                   shown: {first_shown_at: '2026-12-01T00:02:00.000Z', first_rated_at: null, active_ms: 2000, views: 1},
                                   dropped: {first_shown_at: '2026-12-01T00:03:00.000Z', first_rated_at: '2026-12-01T00:03:10.000Z', active_ms: 7000, views: 1},
                                   gone: {first_shown_at: '2026-12-01T00:04:00.000Z', first_rated_at: null, active_ms: 1, views: 1}},
            sittings: [{start: '2026-12-01T00:00:00.000Z', end: '2026-12-01T00:10:00.000Z', active_ms: 59001}]};
// v2's verdict for `won` is the newer one, so it wins the verdict carry-over, but its timing is smaller and later
const v2 = {bind_sha: 'B', cards: {won: {first_shown_at: '2026-12-02T00:00:00.000Z', first_rated_at: '2026-12-02T00:01:00.000Z', active_ms: 9000, views: 1}},
            sittings: [{start: '2026-12-02T00:00:00.000Z', end: '2026-12-02T00:05:00.000Z', active_ms: 9000}]};
const other = {bind_sha: 'OTHER', cards: {won: {first_shown_at: '2026-11-01T00:00:00.000Z', active_ms: 999999, views: 9}},
               sittings: [{start: '2026-11-01T00:00:00.000Z', end: '2026-11-01T01:00:00.000Z', active_ms: 999999}]};
const c = rs.rsTimeCarry([v2, other, v1], ['won', 'shown', 'dropped', 'legacy', 'new'], 'B');
assert.deepEqual(Object.keys(c.cards).sort(), ['dropped', 'shown', 'won']);
assert.deepEqual(c.cards.won, {first_shown_at: '2026-12-01T00:00:00.000Z', first_rated_at: '2026-12-01T00:01:00.000Z', active_ms: 50000, views: 3});
assert.equal(c.cards.shown.first_rated_at, null);
assert.ok(c.sittings.length === 2 && c.sittings.every((s) => s.carried === true));
assert.equal(rs.rsTimeCarry([v1], ['won'], null), null);           // no bind, no carry
assert.equal(rs.rsTimeCarry([other], ['won'], 'B'), null);         // another bind only: nothing
const x = rs.rsTimingExport(rs.rsTimeMerge(c, {cards: {}, sittings: [{start: '2026-12-21T00:00:00.000Z', end: '2026-12-21T00:01:00.000Z', active_ms: 1500}]}),
                            ['won', 'shown', 'dropped', 'legacy', 'new'], -480);
assert.equal(x.active_ms_total, 1500);
assert.equal(x.active_ms_total_with_carried, 1500 + 59001 + 9000);
assert.equal(x.cards_rated, 2);
''')


def test_time_save_failure_is_silent_and_verdicts_still_save(tmp_path):
    """With the timing key unwritable (and with a save that throws), a verdict still lands, is announced, and
    sets no save-failed state; the verdict key is written before the timing key is tried. Kills: timing saved
    first, a timing failure taking the verdict's save-failed path, a timing throw escaping into the page."""
    node(tmp_path, r'''
const K = rs.rsStateKey('sh', 'aaaa'), TK = rs.rsTimeKey('sh', 'aaaa');
for (const mode of ['quota', 'throw']) {
  const st = recordingStorage();
  st.failSetKey = 'reviewsheet-time';
  const e = fakeEnv();
  const save = mode === 'quota' ? (m) => rs.rsTimeSave(st, TK, m, null) : () => { throw new Error('boom'); };
  const t = e.timer({save});
  const said = [];
  let model = {state: rs.rsEmptyState(), pending: [], writable: true, saveFailed: false};
  rs.rsVerdictThenTiming(() => {
    model = rs.rsCommit(model, {type: 'rate', id: 'a', verdict: 'level', toggle: true}, st, K, iso(T0));
    said.push('Card a: level');
  }, () => t.rated('a', model.state.cards.a.rated_at));
  assert.equal(JSON.parse(st.getItem(K)).cards.a.verdict, 'level');
  assert.deepEqual(said, ['Card a: level']);
  assert.equal(model.saveFailed, false);
  assert.equal(st.getItem(TK), null);
  assert.equal(st.log[0], K);                                       // the verdict first
  assert.equal(t.mem().cards.a.first_rated_at, iso(T0));          // kept in memory for the next try
}
assert.deepEqual(rs.rsTimeSave(null, 'k', {}, null), {ok: false});
// a timing step that throws never stops the verdict, and its result is the verdict's
assert.equal(rs.rsVerdictThenTiming(() => 7, () => { throw new Error('x'); }), 7);
// a later save that works writes what the failed ones kept
const st2 = fakeStorage(); st2.failSetKey = 'reviewsheet-time';
const t2 = fakeEnv().timer({save: (m) => rs.rsTimeSave(st2, TK, m, 'bs')});
t2.rated('a', iso(T0));
st2.failSetKey = null;
t2.pagehide();
assert.equal(rs.rsTimeParse(st2.getItem(TK)).cards.a.first_rated_at, iso(T0));
assert.equal(JSON.parse(st2.getItem(TK)).bind_sha, 'bs');
''')


def test_timing_carries_when_the_verdict_key_already_exists(tmp_path):
    """Timing carries whenever this page's timing key is empty, even when the verdict key exists (so verdict
    carry-over does not run and verdicts are not re-carried); only from keys with this bind; never without a
    bind or with carry-over off; and never over a timing key that holds something."""
    node(tmp_path, r'''
const K = rs.rsStateKey('sh', 'new1'), TK = rs.rsTimeKey('sh', 'new1');
const early = {bind_sha: 'B', cards: {a: {first_shown_at: '2026-12-01T00:00:00.000Z', first_rated_at: null, active_ms: 3000, views: 1}},
               sittings: [{start: '2026-12-01T00:00:00.000Z', end: '2026-12-01T00:01:00.000Z', active_ms: 3000}]};
const st = fakeStorage({[K]: JSON.stringify({cards: {a: {verdict: 'level'}}, bind_sha: 'B'}),
  [rs.rsTimeKey('sh', 'old1')]: JSON.stringify(early),
  [rs.rsTimeKey('sh', 'old2')]: JSON.stringify({bind_sha: 'OTHER', cards: {a: {active_ms: 99999, views: 9}}, sittings: []}),
  [rs.rsTimeKey('sh_other', 'x')]: JSON.stringify(Object.assign({}, early, {cards: {a: {active_ms: 77777}}})),
  'reviewsheet:sh:old1': JSON.stringify({cards: {a: {verdict: 'cant_tell'}}, bind_sha: 'B'})});
assert.equal(rs.rsBootstrap(st, K, 'T').fresh, undefined);           // verdict key present: no verdict carry
const o = {sheet: 'sh', key: TK, bindSha: 'B', carryOver: true, order: ['a', 'b']};
const c = rs.rsTimeCarryAtBoot(st, o);
assert.deepEqual(c.cards.a, {first_shown_at: '2026-12-01T00:00:00.000Z', first_rated_at: null, active_ms: 3000, views: 1});
assert.equal(c.sittings[0].carried, true);
assert.equal(rs.rsTimeCarryAtBoot(st, Object.assign({}, o, {bindSha: null})), null);
assert.equal(rs.rsTimeCarryAtBoot(st, Object.assign({}, o, {carryOver: false})), null);
assert.equal(rs.rsTimeCarryAtBoot(st, Object.assign({}, o, {bindSha: 'NONE'})), null);
st.setItem(TK, JSON.stringify({cards: {}, sittings: []}));
assert.equal(rs.rsTimeCarryAtBoot(st, o), null);                    // this page's key holds something
assert.equal(JSON.parse(st.getItem(K)).cards.a.verdict, 'level');   // the verdict key is untouched
''')


def test_timing_never_touches_the_verdict_key(tmp_path):
    """Timer flushes leave the verdict key's bytes (and its saved_at) as they were; with no verdict key, they
    never create one, so a rebuild whose carry-over only left verdicts out (rsCarryWrites false) still carries
    once the missing alias is added. Kills: timing written into the verdict state."""
    node(tmp_path, r'''
const K = rs.rsStateKey('sh', 'k1'), TK = rs.rsTimeKey('sh', 'k1');
const st = fakeStorage();
let m = {state: rs.rsEmptyState(), pending: [], writable: true, saveFailed: false, bindSha: 'B'};
m = rs.rsCommit(m, {type: 'rate', id: 'a', verdict: 'level', toggle: true}, st, K, iso(T0));
const before = st.getItem(K);
const e = fakeEnv();
const t = e.timer({save: (x) => rs.rsTimeSave(st, TK, x, 'B')});
t.current('a'); e.go(5000); t.tick(); t.rated('a', iso(T0)); e.go(5000); t.pagehide(); t.flush();
assert.equal(st.getItem(K), before);
assert.ok(rs.rsTimeParse(st.getItem(TK)).cards.a.active_ms > 0);
// alias-fix rebuild: an earlier build's verdict this sheet lacks is left out, nothing is written, timing saves
// run, and the verdict key stays empty so the fixed rebuild still carries the verdict
const K2 = rs.rsStateKey('sh', 'k2'), TK2 = rs.rsTimeKey('sh', 'k2');
const st2 = fakeStorage({'reviewsheet:sh:old': JSON.stringify({cards: {a: {verdict: 'sidewalk', rated_at: iso(T0)}}, bind_sha: 'B', saved_at: iso(T0)})});
const o = {sheet: 'sh', key: K2, bindSha: 'B', carryOver: true, order: ['a'], verdicts: ['yes', 'no']};
const c1 = rs.rsCarryAtBoot(st2, o);
assert.equal(c1.dropped, 1); assert.equal(rs.rsCarryWrites(c1), false);
const t2 = fakeEnv().timer({save: (x) => rs.rsTimeSave(st2, TK2, x, 'B')});
t2.current('a'); t2.pagehide(); t2.flush();
assert.notEqual(st2.getItem(TK2), null);
assert.equal(st2.getItem(K2), null);
assert.equal(rs.rsBootstrap(st2, K2, 'T').fresh, true);
const c2 = rs.rsCarryAtBoot(st2, Object.assign({}, o, {aliases: {sidewalk: 'yes'}}));
assert.equal(c2.state.cards.a.verdict, 'yes');
''')


def test_timer_saves_on_pagehide_hidden_card_change_and_tick_only_when_changed(tmp_path):
    """Saves come on a current-card change, when the tab is hidden, on pagehide and on a tick, and only when
    something changed: an idle tick, a second pagehide and a visible visibilitychange save nothing."""
    node(tmp_path, r'''
const e = fakeEnv();
const t = e.timer();
const n = () => e.saves.length;
t.tick(); assert.equal(n(), 0);                                     // nothing yet
t.current('a'); assert.equal(n(), 1);                               // card change
t.current('a'); assert.equal(n(), 1);                               // same card: no change
e.go(3000); t.tick(); assert.equal(n(), 2);                         // active time
t.tick(); assert.equal(n(), 2);                                     // nothing new
e.go(2000); t.visibility(); assert.equal(n(), 2);                   // still visible: no save
e.visible = false; t.visibility(); assert.equal(n(), 3);            // hidden: saves the 2 s
e.go(600000); t.tick(); assert.equal(n(), 3);                       // hidden time is not credited
e.visible = true; t.visibility(); t.input(); e.go(1000);
t.pagehide(); assert.equal(n(), 4);
t.pagehide(); assert.equal(n(), 4);
e.go(1500); t.current(null); assert.equal(n(), 5);                 // leaving a card saves the time on it
assert.deepEqual(e.saves[e.saves.length - 1].cards.a, {first_shown_at: iso(T0), first_rated_at: null, active_ms: 7500, views: 1});
t.current('b'); t.current('a');
assert.equal(t.mem().cards.a.views, 2);
assert.equal(rs.RS_TIME_TICK_MS, 15000);
''')


def test_export_keys_are_exact(tmp_path):
    """The export's top-level and per-card keys, exactly, with the optional ones named; `timing` sits after
    `cards` (and verdict_aliases) and before `meta`; `verdicts` and `cards` keep today's membership."""
    out = node(tmp_path, r'''
let s = rs.rsEmptyState();
s = rs.rsApply(s, {type: 'rate', id: 'p1', verdict: 'level', at: iso(T0)});
s = rs.rsApply(s, {type: 'note', id: 'p2', text: 'n'});
const base = {sheet: 'sh', itemsSha: 'abcd', order: ['p1', 'p2', 'p3'], adjustments: {}, now: iso(T0)};
const e = fakeEnv();
const t = e.timer();
t.current('p3'); e.go(4000); t.current('p1'); e.go(1000); t.rated('p1', iso(T0));
const timing = rs.rsTimingExport(t.flush(), base.order, 60);
const plain = rs.rsExport(s, base);
const full = rs.rsExport(s, Object.assign({}, base, {timing, verdictAliases: {old: 'level'}, exportMeta: {r: 1}}));
console.log(JSON.stringify({plain, full}));
''')
    got = json.loads(out)
    plain, full = got['plain'], got['full']
    seven = ['sheet', 'items_sha256_16', 'exported_at', 'image_adjustments', 'review_notes', 'verdicts', 'cards']
    assert list(plain) == seven
    assert list(full) == seven + ['verdict_aliases', 'timing', 'meta']
    assert full['verdicts'] == plain['verdicts'] == {'p1': 'level', 'p2': None}      # p3 was only shown
    assert list(full['cards']) == list(plain['cards']) == ['p1', 'p2']
    assert list(full['cards']['p1']) == ['verdict', 'note', 'looked_around', 'rated_at']
    timing = full['timing']
    assert list(timing) == ['cards', 'sittings', 'active_ms_total', 'active_ms_total_with_carried', 'cards_rated',
                            'tz_offset_min']
    assert list(timing['cards']) == ['p1', 'p3']                                     # page order
    assert list(timing['cards']['p1']) == ['first_shown_at', 'first_rated_at', 'active_ms', 'views']
    assert timing['cards']['p3']['active_ms'] == 4000 and timing['cards']['p1']['active_ms'] == 1000
    assert list(timing['sittings'][0]) == ['start', 'end', 'active_ms']               # carried: true only when carried
    assert (timing['active_ms_total'], timing['cards_rated'], timing['tz_offset_min']) == (5000, 1, 60)
    for k in ('first_shown_at', 'first_rated_at'):
        assert re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z', timing['cards']['p1'][k])


def _mount():
    js = MODULE_JS.read_text(encoding='utf-8')
    return js[js.index('function rsMount('):]


def test_input_listeners_use_capture():
    """Pannellum swallows bubbling events, so the input listeners that keep the clock awake are on window, in
    the capture phase, passive, for every input kind; visibility, pagehide and the tick are wired too."""
    mount = _mount()
    m = re.search(r"for \(const type of \[([^\]]*)\]\) \{\n\s*window\.addEventListener\(type, [^\n]*"
                  r"\{capture: true, passive: true\}\);", mount)
    assert m, 'no capture-phase input listener loop in rsMount'
    assert re.findall(r"'(\w+)'", m.group(1)) == ['keydown', 'pointerdown', 'pointermove', 'wheel', 'scroll']
    assert "document.addEventListener('visibilitychange'" in mount
    assert "window.addEventListener('pagehide'" in mount
    assert 'setInterval(' in mount and 'RS_TIME_TICK_MS' in mount
    # the input listeners come before the key handler that rates, so a key's input step is taken first
    assert mount.index('{capture: true, passive: true}') < mount.index("window.addEventListener('keydown', (e) => {")
    # a rating goes through rsVerdictThenTiming: verdict first, timing second
    rate = mount[mount.index('function rate('):]
    assert 'rsVerdictThenTiming(' in rate[:rate.index('\n  }\n')]


def test_storage_event_rehides_decided_cards():
    """Another tab's rating repaints this tab; with Hide decided on, the hide pass runs first, so a card the
    other tab decided hides here too, but not the card the rater is on, or one still held. Only a changed verdict
    on that card is announced (test_review_sheet_browser.py drives this)."""
    mount = _mount()
    handler = mount[mount.index("window.addEventListener('storage', (e) => {"):]
    handler = handler[:handler.index('\n  });\n')]
    assert re.search(r'state = s;\n\s*if \(hideOn\) hidePass\(hidden\.has\(card\) \? null : card\);[^\n]*\n\s*paintAll\(\);', handler), handler
    assert handler.count('announce(') == 1 and re.search(r'if \(v !== was\) \{\n\s*announce\(', handler)


def test_a_long_unbroken_sitting_stays_one(tmp_path):
    """45 minutes of steady work is one sitting: the 30-minute gap runs from the sitting's last credited moment,
    not from its start (review 1 S3). Kills: the gap measured from `start`."""
    node(tmp_path, r'''
let s = [];
for (let m = 1; m <= 45; m++) s = rs.rsSittingStep(s, T0, T0 + m * 60000, 60000);
assert.equal(s.length, 1);
assert.deepEqual(s[0], {start: iso(T0), end: iso(T0 + 45 * 60000), active_ms: 45 * 60000});
''')


def test_the_timer_keeps_the_first_view_and_flush_credits_the_last_stretch(tmp_path):
    """The tab's own record keeps a card's first first_shown_at across later views (a stored minimum would hide an
    overwrite, so this reads mem()), and flush() credits the time since the last event before it saves, so an
    export taken mid-stretch counts it (review 1 S3). Kills: first_shown_at rewritten per view, flush without a step."""
    node(tmp_path, r'''
const e = fakeEnv();
const t = e.timer();
t.current('a');
e.go(2000); t.current('b');
e.go(2000); t.current('a');
assert.equal(t.mem().cards.a.first_shown_at, iso(T0));
assert.equal(t.mem().cards.a.views, 2);
const e2 = fakeEnv();
const t2 = e2.timer();
t2.current('a');
const before = e2.saves.length;
e2.go(5000);
const saved = t2.flush();
assert.equal(e2.saves.length, before + 1);
assert.equal(saved.cards.a.active_ms, 5000);
assert.equal(saved.sittings[0].active_ms, 5000);
''')
