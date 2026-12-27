"""Parity pins for the shared review-sheet module (#242; sidewalk-auto-labeler's numbers, as in
test_review_sheet.py).

Raters rely on click-to-hide, Undo / Ctrl+Z and re-click-to-clear on every card-based GT page.
test_review_sheet.py checks them as pure functions; this file pins the storage keys their saved
verdicts live under and checks that the page wires the features in. Kept in its own file so
branches that carry their own copy of test_review_sheet.py merge without conflicts.
"""
import re

from sidewalk_panorama_tools import review_sheet as rs
from test_review_sheet import MODULE_JS, run_node



def test_storage_keys_are_pinned(tmp_path):
    """Saved verdicts are found by key: a changed items hash or key shape silently starts every page a rater
    has part-rated empty (#242). These literals must never change; a new hash scheme needs a migration."""
    assert rs.items_sha(['a', 'b']) == '0473ef2dc0d324ab'
    assert rs.items_sha(['a', 'b'], bind='x') == '9aac8e328139283f'
    run_node(tmp_path, r'''
assert.equal(rs.rsStateKey('sh', '0473ef2dc0d324ab'), 'reviewsheet:sh:0473ef2dc0d324ab');
assert.equal(rs.rsUndoKey('sh', '0473ef2dc0d324ab'), 'reviewsheet-undo:sh:0473ef2dc0d324ab');
assert.equal(rs.rsTimeKey('sh', '0473ef2dc0d324ab'), 'reviewsheet-time:sh:0473ef2dc0d324ab');   // #276
''')


def test_parity_features_are_wired():
    """#242: click-to-hide, Undo / Ctrl+Z and re-click-to-clear are tested as pure functions above; this
    checks the page actually calls them, so a refactor of rsMount cannot drop one unnoticed. It looks
    for the calls, not their exact text around them."""
    js = MODULE_JS.read_text(encoding='utf-8')
    mount = js[js.index('function rsMount('):]
    # A click rates with toggle on (re-click clears), in the grid and in the zoom view.
    assert len(re.findall(r'\brate\(\w+, b\.dataset\.verdict, true\)', mount)) >= 2
    rate = mount[mount.index('function rate('):]
    rate = rate[:rate.index('\n  }\n')]
    assert re.search(r"commit\(\{type: 'rate', id, verdict, toggle\b", rate)
    assert 'recordUndo(' in rate
    # Click-to-hide, in the grid and in the zoom view.
    assert len(re.findall(r'\brsClickHides\(state, \w+, hideOn\)', mount)) >= 2
    # Undo: recorded, popped and applied; the button and Ctrl+Z / Cmd+Z both reach it.
    for fn in ('rsUndoPush(', 'rsUndoPop(', 'rsUndoAction('):
        assert fn in mount, fn
    assert "$('rs-undo').addEventListener('click', doUndo)" in mount
    assert re.search(r"a\.type === 'undo'\) doUndo\(\)", mount)


# --- #242 card-page parity: the crosswalk pages' features on the module -------------------------

import hashlib  # noqa: E402
import json  # noqa: E402

import pytest  # noqa: E402
from test_review_sheet import sheet  # noqa: E402


def _cfg(page):
    return json.loads(page.split('rsMount(')[-1].rsplit(');', 1)[0])


def test_export_name_carries_task_and_time(tmp_path):
    """The download names its task and when it was made (a rater found "verdicts_<rater>" not good enough); an old
    caller's export_name still works, as the label; newest_export finds the latest by its timestamp."""
    run_node(tmp_path, r'''
const d = new Date(2026, 11, 5, 9, 7);
assert.equal(rs.rsExportName('ns_stretch_220', 'rater1', d), 'ns_stretch_220__rater1__2026-12-05_0907.json');
assert.equal(rs.rsExportName('tilt_check_223', null, d), 'tilt_check_223__2026-12-05_0907.json');
assert.equal(rs.rsExportName('cw', 'a b/c:d', d), 'cw__a_b_c_d__2026-12-05_0907.json');
assert.equal(rs.rsExportName('cw_earlier_work', '', new Date(2026, 0, 2, 23, 59)), 'cw_earlier_work__2026-01-02_2359.json');
''')
    assert _cfg(sheet(export_label='rater1'))['exportLabel'] == 'rater1'
    assert _cfg(sheet())['exportLabel'] == 'v'                                  # export_name='v.json', deprecated
    assert _cfg(sheet(export_name=None))['exportLabel'] is None
    assert _cfg(sheet(export_name='verdicts__rater1.json'))['exportLabel'] == 'verdicts__rater1'   # 220-teacher-spotcheck
    assert 'exportName' not in _cfg(sheet())
    for n in ('ns__rater1__2026-12-05_0907.json', 'ns__rater1__2026-12-14_1010.json', 'ns__rater1__2026-12-14_1010 (1).json',
              'ns__rater2__2026-12-31_0000.json', 'ns_earlier_work__2026-12-31_0000.json', 'ns__rater1__x.json'):
        (tmp_path / n).write_text('{}', encoding='utf-8')
    assert rs.newest_export(tmp_path, 'ns', 'rater1').name == 'ns__rater1__2026-12-14_1010 (1).json'
    assert rs.newest_export(tmp_path, 'ns', 'rater3') is None


def test_rated_at_is_stamped_exported_and_undone(tmp_path):
    """rsCommit stamps rate and clear; undo puts the earlier time back exactly; the export carries rated_at
    only when present (the pinned seven-key shape is checked in test_review_sheet.py)."""
    run_node(tmp_path, r'''
const st = fakeStorage(), K = 'reviewsheet:s:k';
let m = {state: rs.rsEmptyState(), pending: [], writable: true, saveFailed: false, bindSha: null};
m = rs.rsCommit(m, {type: 'rate', id: 'a', verdict: 'level', toggle: true, adjust: null}, st, K, '2026-12-15T10:00:00.000Z');
assert.equal(m.state.cards.a.rated_at, '2026-12-15T10:00:00.000Z');
assert.equal(JSON.parse(st.dump()[K]).bind_sha, null);                   // written on every save
const before = m.state.cards.a;
m = rs.rsCommit(m, {type: 'rate', id: 'a', verdict: 'level', toggle: true, adjust: null}, st, K, '2026-12-15T10:05:00.000Z');
assert.deepEqual([m.state.cards.a.verdict, m.state.cards.a.rated_at], [null, '2026-12-15T10:05:00.000Z']);   // re-click clears
const u = rs.rsUndoPush([], 'a', before, m.state.cards.a);
const back = rs.rsApply(m.state, rs.rsUndoAction(u[0])).cards.a;
assert.deepEqual(back, {verdict: 'level', note: '', looked_around: false, rated_at: '2026-12-15T10:00:00.000Z'});
const cleared = rs.rsUndoPush([], 'a', m.state.cards.a, back);          // undo of a rate on a cleared card
assert.deepEqual(rs.rsApply(rs.rsEmptyState(), rs.rsUndoAction(cleared[0])).cards.a.rated_at, '2026-12-15T10:05:00.000Z');
m = rs.rsCommit(m, {type: 'note', id: 'b', text: 'x'}, st, K, 'T');
assert.equal(m.state.cards.b.rated_at, undefined);                       // a note is not a verdict change
const e = rs.rsExport(rs.rsApply(m.state, rs.rsUndoAction(u[0])), {sheet: 's', itemsSha: 'k', order: ['a', 'b'], adjustments: {}, now: 'T'});
assert.equal(e.cards.a.rated_at, '2026-12-15T10:00:00.000Z');
assert.equal('rated_at' in e.cards.b, false);
''')


def test_carry_over_and_legacy_import(tmp_path):
    """A rebuilt page (same sheet and bind, other cards) starts from the earlier version's verdicts; another
    bind or an old blob without bind_sha does not; nothing happens when the page's own key exists; the
    legacy crosswalk key converts exactly and fills only undecided cards; no other key's bytes change;
    cards not on the page are dropped; the carried flag survives undo and goes when the rater re-rates."""
    run_node(tmp_path, r'''
const old1 = {cards: {a: {verdict: 'level', note: '', looked_around: false, rated_at: '2026-12-01T00:00:00.000Z'},
                      gone: {verdict: 'level', note: '', looked_around: false},
                      b: {verdict: null, note: 'look again', looked_around: false}}, review_notes: {summary: ''}, bind_sha: 'B1'};
const old2 = {cards: {a: {verdict: 'cant_tell', note: '', looked_around: false, rated_at: '2026-12-02T00:00:00.000Z'},
                      b: {verdict: 'strong_tilt', note: '', looked_around: false}}, review_notes: {summary: ''}, bind_sha: 'B1'};
const other = {cards: {c: {verdict: 'level', note: '', looked_around: false}}, review_notes: {summary: ''}, bind_sha: 'B2'};
const noBind = {cards: {c: {verdict: 'level', note: '', looked_around: false}}, review_notes: {summary: ''}};
const legacy = JSON.stringify({a: {verdict: 'slight_tilt', note: '', rated_at: '2026-12-03T00:00:00Z'},
  c: {verdict: 'level', note: 'n', rated_at: 'prefill'}, d: {verdict: '', note: 'cleared', rated_at: '2026-12-03T01:00:00Z'},
  e: {verdict: 'level', note: '', rated_at: 'whenever'}, f: 'junk'});
// the exact conversion
assert.deepEqual(rs.rsLegacyState(legacy, 'cw274_v1').cards, {
  a: {verdict: 'slight_tilt', note: '', looked_around: false, rated_at: '2026-12-03T00:00:00.000Z'},
  c: {verdict: 'level', note: 'n', looked_around: false, carried: true},
  d: {verdict: null, note: 'cleared', looked_around: false, rated_at: '2026-12-03T01:00:00.000Z'},
  e: {verdict: 'level', note: '', looked_around: false}});
assert.equal(rs.rsLegacyState(legacy, 'other_shape'), null);
assert.equal(rs.rsLegacyState('{bad', 'cw274_v1'), null);
assert.equal(rs.rsLegacyState(null, 'cw274_v1'), null);
assert.equal(rs.rsLegacyState('{"a":{"verdict":"level"}}', 'cw274_v1', {level: 'fine'}).cards.a.verdict, 'fine');   // aliases
// merge: decided beats undecided, newer rated_at wins, cards not on the page dropped
const r = rs.rsCarryOver([old1, old2], ['a', 'b', 'c']);
assert.deepEqual(r.cards, {a: Object.assign({}, old2.cards.a, {carried: true}), b: Object.assign({}, old2.cards.b, {carried: true})});
assert.equal(r.n, 2);
assert.equal(rs.rsCarryOver([old2, old1], ['a']).cards.a.verdict, 'cant_tell');   // newer time wins in either order
// at boot: only same-bind states (not an old blob without bind_sha), then legacy fills undecided cards
const K = 'reviewsheet:s:new';
const init = {'reviewsheet:s:o1': JSON.stringify(old1), 'reviewsheet:s:o2': JSON.stringify(old2),
  'reviewsheet:s:o3': JSON.stringify(other), 'reviewsheet:s:o4': JSON.stringify(noBind),
  'reviewsheet:s:o1:corrupt-T': '{bad', 'cw274-rate-x': legacy, 'reviewsheet:t:o5': JSON.stringify(old2)};
const st = fakeStorage(init);
assert.equal(rs.rsBootstrap(st, K, 'T').fresh, true);
const o = {sheet: 's', key: K, bindSha: 'B1', carryOver: true, legacy: {key: 'cw274-rate-x', shape: 'cw274_v1'}, order: ['a', 'b', 'c', 'd']};
const c = rs.rsCarryAtBoot(st, o);
assert.deepEqual(Object.fromEntries(Object.entries(c.state.cards).map(([k, v]) => [k, [v.verdict, !!v.carried]])),
                 {a: ['cant_tell', true], b: ['strong_tilt', true], c: ['level', true], d: [null, false]});
assert.deepEqual([c.fromOrphans, c.fromLegacy], [2, 1]);
assert.deepEqual(st.dump(), init);                                          // read only: every byte unchanged
assert.equal(rs.rsCarryAtBoot(st, Object.assign({}, o, {bindSha: 'B9', legacy: null})), null);   // another bind
assert.equal(rs.rsCarryAtBoot(st, Object.assign({}, o, {carryOver: false})).fromOrphans, 0);
// no carry when the page's own key exists: rsBootstrap is not fresh, so the page never calls rsCarryAtBoot
const st2 = fakeStorage(Object.assign({}, init, {[K]: JSON.stringify({cards: {}})}));
assert.equal(rs.rsBootstrap(st2, K, 'T').fresh, undefined);
assert.equal(rs.rsBootstrap(fakeStorage({[K]: '{bad'}), K, 'T').fresh, undefined);
// the carried flag: shown, exported, kept through undo, gone once the rater changes the verdict
let s = c.state;
assert.match(rs.rsView(s, {id: 'a', label: 'A'}, 'card', CFG).stateText, /carried over/);
const before = s.cards.a;
s = rs.rsApply(s, {type: 'rate', id: 'a', verdict: 'level', at: 'T2'});
assert.equal(s.cards.a.carried, undefined);
s = rs.rsApply(s, rs.rsUndoAction(rs.rsUndoPush([], 'a', before, s.cards.a)[0]));
assert.deepEqual(s.cards.a, before);
assert.equal(rs.rsExport(s, {sheet: 's', itemsSha: 'k', order: ['a'], adjustments: {}, now: 'T'}).cards.a.carried, true);
''')
    plain = _cfg(sheet())
    assert plain['carryOver'] is False and plain['bindSha'] is None and 'legacyImport' not in plain   # no bind: no carry
    assert _cfg(sheet(bind='x'))['carryOver'] is True
    assert _cfg(sheet(bind='x'))['bindSha'] == hashlib.sha256(b'x').hexdigest()[:16]
    leg = {'key': 'cw274-rate-s7', 'shape': 'cw274_v1'}
    assert _cfg(sheet(legacy_import=leg, carry_over=False))['legacyImport'] == leg
    assert _cfg(sheet(carry_over=False))['carryOver'] is False
    for bad in ({'key': '', 'shape': 'cw274_v1'}, {'key': 'k', 'shape': 'flat'}, 'cw274-rate-s7'):
        with pytest.raises(ValueError):
            sheet(legacy_import=bad)


def test_hide_decided_key_is_never_an_orphan(tmp_path):
    """Hide decided is remembered under reviewsheet-ui:<sheet>, outside the state prefix."""
    run_node(tmp_path, r'''
assert.equal(rs.rsUiKey('sh'), 'reviewsheet-ui:sh');
const st = fakeStorage({'reviewsheet:sh:abc': '{"cards":{}}', [rs.rsUiKey('sh')]: '{"hideDecided":true}'});
assert.deepEqual(rs.rsOrphans(st, 'sh', 'reviewsheet:sh:abc'), []);
''')
    js = MODULE_JS.read_text(encoding='utf-8')
    assert 'JSON.stringify({hideDecided: hideOn})' in js and "$('rs-hide').checked = hideOn;" in js


def test_zoom_view_steps_keys_and_images(tmp_path):
    """Arrows step the shown cards in the zoom view and hold at the ends, but never while looking around or
    on a slider; n is Next undecided; the zoom image prefers zoom_img, and the clean variant with marks off;
    a zoom-view click that rates moves on, one that clears stays."""
    run_node(tmp_path, r'''
const ctx = {shortcuts: true, zoomOpen: true, current: 'b', verdicts: CFG.verdicts, cardStep: true, looking: false};
const K = (key, extra, c) => rs.rsKeyAction(Object.assign({key, targetTag: 'DIV'}, extra), Object.assign({}, ctx, c));
assert.deepEqual(K('ArrowLeft'), {type: 'card', step: -1});
assert.deepEqual(K('ArrowRight'), {type: 'card', step: 1});
assert.equal(K('ArrowRight', {}, {looking: true}), null);
assert.equal(K('ArrowRight', {}, {zoomOpen: false}), null);
assert.equal(K('ArrowRight', {targetTag: 'INPUT', targetType: 'range'}), null);
assert.equal(K('ArrowRight', {targetTag: 'TEXTAREA'}), null);
assert.equal(K('ArrowRight', {repeat: true}), null);
assert.deepEqual(K('n'), {type: 'next'});
assert.deepEqual(K('n', {}, {zoomOpen: false, current: null}), {type: 'next'});
assert.equal(K('n', {targetTag: 'TEXTAREA'}), null);
assert.equal(K('n', {ctrlKey: true}), null);
const order = ['a', 'b', 'c', 'd'];
assert.deepEqual(rs.rsStepCard(order, new Set(['c']), 'b', 1), {id: 'd', held: false});
assert.deepEqual(rs.rsStepCard(order, new Set(['c']), 'c', -1), {id: 'b', held: false});   // the open card may be hidden
assert.deepEqual(rs.rsStepCard(order, new Set(), 'a', -1), {id: 'a', held: true});
assert.deepEqual(rs.rsStepCard(order, new Set(['d']), 'c', 1), {id: 'c', held: true});
assert.equal(rs.rsZoomSrc({img: 'i'}, true), 'i');
assert.equal(rs.rsZoomSrc({img: 'i', zoom_img: 'z'}, false), 'z');
assert.equal(rs.rsZoomSrc({img: 'i', zoom_img: 'z', zoom_img_clean: 'c'}, true), 'z');
assert.equal(rs.rsZoomSrc({img: 'i', zoom_img_clean: 'c'}, false), 'c');
''')
    js = MODULE_JS.read_text(encoding='utf-8')
    mount = js[js.index('function rsMount('):]
    assert 'if (rsDecided(state, id)) advance(id, true);' in mount           # rates, then moves; a clear stays
    assert "else if (a.type === 'card') stepCard(a.step, false);" in mount
    assert "else if (a.type === 'next') advance(" in mount
    tpl = rs._asset('review_sheet_page.html')
    assert 'id="rs-card-prev" aria-keyshortcuts="ArrowLeft"' in tpl and 'id="rs-card-next" aria-keyshortcuts="ArrowRight"' in tpl


def test_caption_zoom_images_and_data_uri_dedup():
    """A single-image card's caption sits under its image, tied by aria-describedby; zoom_img and
    zoom_img_clean reach the config (clean turns on the m key); a data: URI image is not repeated."""
    data = 'data:image/jpeg;base64,' + 'A' * 400
    page = sheet(cards=[{'id': 'a', 'label': 'A', 'img': data, 'alt': 'a', 'caption': 'conf 0.62 <b>',
                         'zoom_img': 'big/a.jpg', 'zoom_img_clean': 'big/a_clean.jpg'},
                        {'id': 'b', 'label': 'B', 'img': 'b.jpg', 'alt': 'b'}])
    assert 'id="open-a" data-id="a" aria-describedby="cap-a"' in page
    assert '<p class="rs-caption" id="cap-a">conf 0.62 &lt;b&gt;</p>' in page
    assert 'aria-describedby="cap-b"' not in page
    assert page.count(data) == 1                                            # in the <img> only
    cfg = _cfg(page)
    a, b = cfg['cards']
    assert 'img' not in a and b['img'] == 'b.jpg'
    assert (a['caption'], a['zoom_img'], a['zoom_img_clean']) == ('conf 0.62 <b>', 'big/a.jpg', 'big/a_clean.jpg')
    assert cfg['clean'] is True and '<kbd>m</kbd>' in page
    assert 'clean' not in _cfg(sheet())
    js = MODULE_JS.read_text(encoding='utf-8')
    assert "if (c.img == null) c.img = document.getElementById('img-' + c.id).getAttribute('src');" in js
    with pytest.raises(ValueError):
        sheet(cards=[{'id': 'a', 'label': 'A', 'img': 'a.jpg', 'alt': 'a', 'zoom_img': ' '}])



def test_carry_over_keeps_a_later_clear_notes_and_the_summary(tmp_path):
    """Review fixes: a verdict cleared in a later version is not resurrected by an older one (v1 a=yes at t1;
    v2 carried it, then the rater cleared it at t2; the v3 rebuild starts a undecided, not carried); the winner's
    note comes with it; the review summary comes from the newest state; the banner names what came."""
    run_node(tmp_path, r'''
const st = (cards, summary, bind) => ({cards, review_notes: {summary: summary || ''}, bind_sha: bind === undefined ? 'B' : bind});
const v1 = st({a: {verdict: 'level', note: '', looked_around: false, rated_at: '2026-12-01T00:00:00.000Z'}}, 'first pass');
// v2: carried from v1, then cleared by the rater (rsApply drops carried and stamps the clear)
let v2 = st(rs.rsCarryOver([v1], ['a', 'b']).cards, '');
assert.equal(v2.cards.a.carried, true);
v2 = Object.assign(rs.rsApply(v2, {type: 'clear', id: 'a', at: '2026-12-02T00:00:00.000Z'}), {bind_sha: 'B'});
v2 = rs.rsApply(v2, {type: 'note', id: 'b', text: 'kerb ramp?'});
v2.review_notes.summary = 'second pass';
// v3: the rebuild, orphans in either order
for (const states of [[v1, v2], [v2, v1]]) {
  const r = rs.rsCarryOver(states, ['a', 'b']);
  assert.deepEqual(r.cards.a, {verdict: null, note: '', looked_around: false, rated_at: '2026-12-02T00:00:00.000Z'});
  assert.equal(r.cards.b.note, 'kerb ramp?');
  assert.equal(r.n, 0);
  assert.equal(r.summary, 'second pass');                                    // the newest rated_at's state
}
// the winner's note goes with it: newer verdict without a note beats an older one with a note
const old = st({a: {verdict: 'level', note: 'old note', looked_around: false, rated_at: '2026-12-01T00:00:00.000Z'}});
const neu = st({a: {verdict: 'cant_tell', note: '', looked_around: false, rated_at: '2026-12-03T00:00:00.000Z'}});
assert.deepEqual(rs.rsCarryOver([neu, old], ['a']).cards.a,
                 {verdict: 'cant_tell', note: '', looked_around: false, rated_at: '2026-12-03T00:00:00.000Z', carried: true});
// no rated_at anywhere: the summary of the state that won the most cards
const s1 = st({a: {verdict: 'level'}}, 'one card');
const s2 = st({a: {verdict: null, note: 'x'}, b: {verdict: 'level'}, c: {verdict: 'level'}}, 'two cards');
assert.equal(rs.rsCarryOver([s2, s1], ['a', 'b', 'c']).summary, 'two cards');
assert.equal(rs.rsCarryOver([st({a: {verdict: 'level'}})], ['a']).summary, '');
// at boot: the summary comes over; a legacy verdict never fills a card cleared on the module
const storage = fakeStorage({'reviewsheet:s:v2': JSON.stringify(v2),
                             'cw274-rate-x': JSON.stringify({a: {verdict: 'level', note: '', rated_at: '2026-11-01T00:00:00Z'}})});
const c = rs.rsCarryAtBoot(storage, {sheet: 's', key: 'reviewsheet:s:v3', bindSha: 'B', carryOver: true,
                                     legacy: {key: 'cw274-rate-x', shape: 'cw274_v1'}, order: ['a', 'b']});
assert.equal(c.state.cards.a.verdict, null);
assert.equal(c.state.review_notes.summary, 'second pass');
assert.deepEqual([c.fromOrphans, c.fromLegacy, c.notes, c.summary], [0, 0, 1, true]);
// the banner
assert.equal(rs.rsCarryMessage(c), 'Carried over 1 note and the review notes from an earlier version of this page.');
assert.equal(rs.rsCarryMessage({fromOrphans: 2, fromLegacy: 1, notes: 0, summary: false}),
             'Carried over 3 verdicts from an earlier version of this page.');
assert.equal(rs.rsCarryMessage({fromOrphans: 1, fromLegacy: 0, notes: 2, summary: true}),
             'Carried over 1 verdict, 2 notes and the review notes from an earlier version of this page.');
assert.equal(rs.rsCarryMessage({fromOrphans: 0, fromLegacy: 0, notes: 0, summary: false}), '');
''')
    js = MODULE_JS.read_text(encoding='utf-8')
    mount = js[js.index('function rsMount('):]
    # a failed carry write keeps the state and takes the save-failed path; a failed read says so
    assert 'let saveFailed = !boot.writable || carryUnsaved;' in mount and 'carriedMsg = rsCarryMessage(c);' in mount
    assert 'Carrying verdicts over from an earlier version of this page failed' in mount
    # Export at close only if every card is still decided then
    assert 'const toExport = closeToExport && rsNextUndecided(order, state, id) == null;' in mount


# --- PR 243 review fixes (Fable 5.2 and Gemini 4 Neon) ----------------------------------------------

def test_timestamped_clear_beats_untimestamped_verdict(tmp_path):
    """A legacy prefill (carried, no rated_at) carried to v1, cleared by the rater on v2, stays cleared on
    the v3 rebuild in either orphan order: a candidate with a rated_at beats one without."""
    run_node(tmp_path, r'''
const v1 = {cards: {a: {verdict: 'level', note: '', looked_around: false, carried: true}}, review_notes: {summary: ''}, bind_sha: 'B'};
const v2 = {cards: {a: {verdict: null, note: '', looked_around: false, rated_at: '2026-12-20T00:00:00.000Z'}}, review_notes: {summary: ''}, bind_sha: 'B'};
for (const states of [[v1, v2], [v2, v1]]) {
  const r = rs.rsCarryOver(states, ['a']);
  assert.deepEqual([r.cards.a.verdict, r.cards.a.carried, r.n], [null, undefined, 0]);
}
''')


def test_clear_on_undecided_is_a_no_op_and_confirm_is_undoable(tmp_path):
    """0 on a never-rated card stamps nothing and records no undo; a digit for a carried card's own verdict
    (a confirm: carried goes, rated_at comes) is undoable, so Ctrl+Z reverts it, not another card; a repeat
    confirm, which changes only rated_at, records nothing (an undo would show no change); Ctrl+Z held down
    undoes once."""
    run_node(tmp_path, r'''
let s = rs.rsApply(rs.rsEmptyState(), {type: 'clear', id: 'a', at: 'T1'});
assert.equal('rated_at' in s.cards.a, false);
assert.deepEqual(rs.rsUndoPush([], 'a', undefined, s.cards.a), []);
const cleared = {verdict: null, note: '', looked_around: false, rated_at: 'T0'};
assert.equal(rs.rsApply({cards: {a: cleared}}, {type: 'clear', id: 'a', at: 'T1'}).cards.a.rated_at, 'T0');   // first clear's time kept
const before = {verdict: 'level', note: '', looked_around: false, carried: true};
const after = rs.rsApply({cards: {a: before}}, {type: 'rate', id: 'a', verdict: 'level', toggle: false, at: 'T2'}).cards.a;
assert.deepEqual([after.carried, after.rated_at], [undefined, 'T2']);
const stack = rs.rsUndoPush([{id: 'b', prev: null}], 'a', before, after);
assert.equal(stack.length, 2);
assert.deepEqual(rs.rsApply({cards: {a: after}}, rs.rsUndoAction(stack[1])).cards.a, before);
assert.deepEqual(rs.rsUndoPush([], 'a', after, after), []);                // nothing changed: nothing recorded
const again = rs.rsApply({cards: {a: after}}, {type: 'rate', id: 'a', verdict: 'level', toggle: false, at: 'T3'}).cards.a;
assert.deepEqual(rs.rsUndoPush(stack, 'a', after, again), stack);         // a repeat confirm (only rated_at moves): none
const ctx = {shortcuts: true, zoomOpen: false, current: 'a', verdicts: CFG.verdicts};
assert.deepEqual(rs.rsKeyAction({key: 'z', ctrlKey: true, targetTag: 'DIV'}, ctx), {type: 'undo'});
assert.equal(rs.rsKeyAction({key: 'z', ctrlKey: true, repeat: true, targetTag: 'DIV'}, ctx), null);
''')


def test_carry_over_takes_the_newest_save_and_keeps_module_notes(tmp_path):
    """A note, look-around and review summary made on v2 survive the v3 rebuild whatever order localStorage
    lists the keys in (orphans are ordered by saved_at, which every save stamps); a legacy verdict filling an
    undecided card keeps the note and look-around made on this module."""
    run_node(tmp_path, r'''
const t1 = '2026-12-01T00:00:00.000Z';
const v1 = {cards: {a: {verdict: 'level', note: '', looked_around: false, rated_at: t1}}, review_notes: {summary: 'draft 1'}, bind_sha: 'B'};
const st = fakeStorage();
rs.rsUpdate(st, 'reviewsheet:s:ffff', [], v1, '2026-12-01T00:00:01.000Z', {}, 'B');
const v2 = {cards: {a: {verdict: 'level', note: 'verified curb', looked_around: true, rated_at: t1, carried: true}},
            review_notes: {summary: 'final notes'}, bind_sha: 'B'};
rs.rsUpdate(st, 'reviewsheet:s:0001', [], v2, '2026-12-02T00:00:00.000Z', {}, 'B');
assert.equal(JSON.parse(st.dump()['reviewsheet:s:0001']).saved_at, '2026-12-02T00:00:00.000Z');
const o = {sheet: 's', key: 'reviewsheet:s:v3', bindSha: 'B', carryOver: true, legacy: null, order: ['a']};
for (const keys of [['reviewsheet:s:0001', 'reviewsheet:s:ffff'], ['reviewsheet:s:ffff', 'reviewsheet:s:0001']]) {
  const d = st.dump();
  const c = rs.rsCarryAtBoot(fakeStorage(Object.fromEntries(keys.map((k) => [k, d[k]]))), o);
  assert.deepEqual([c.state.cards.a.note, c.state.cards.a.looked_around, c.state.review_notes.summary],
                   ['verified curb', true, 'final notes']);
}
const st2 = fakeStorage({'reviewsheet:s:v1': JSON.stringify({cards: {b: {verdict: null, note: 'check with team', looked_around: true}}, bind_sha: 'B'}),
                         'cw': JSON.stringify({b: {verdict: 'level', note: '', rated_at: 'prefill'}})});
const c2 = rs.rsCarryAtBoot(st2, Object.assign({}, o, {key: 'reviewsheet:s:v2', legacy: {key: 'cw', shape: 'cw274_v1'}, order: ['b']}));
assert.deepEqual(c2.state.cards.b, {verdict: 'level', note: 'check with team', looked_around: true, carried: true});
''')


def test_carry_over_leaves_out_verdicts_the_sheet_does_not_have(tmp_path):
    """A legacy or earlier verdict that is not one of this sheet's (a missing alias) is not carried: the card
    keeps only its note, undecided, and the banner says how many were left out."""
    run_node(tmp_path, r'''
const st = fakeStorage({'cw': JSON.stringify({a: {verdict: 'crosswalk', note: '', rated_at: '2026-12-01T00:00:00Z'},
                                              b: {verdict: 'level', note: '', rated_at: 'prefill'}}),
                        'reviewsheet:s:o': JSON.stringify({cards: {c: {verdict: 'retired', note: 'hm', looked_around: false}}, bind_sha: 'B'})});
const o = {sheet: 's', key: 'reviewsheet:s:new', bindSha: 'B', carryOver: true, legacy: {key: 'cw', shape: 'cw274_v1'},
           order: ['a', 'b', 'c'], verdicts: CFG.verdicts.map((v) => v[0])};
const c = rs.rsCarryAtBoot(st, o);
assert.deepEqual(c.state.cards, {b: {verdict: 'level', note: '', looked_around: false, carried: true},
                                 c: {verdict: null, note: 'hm', looked_around: false}});
assert.deepEqual([c.fromOrphans, c.fromLegacy, c.dropped], [0, 1, 2]);
assert.equal(rs.rsCarryMessage(c), 'Carried over 1 verdict and 1 note from an earlier version of this page. ' +
             "2 earlier verdicts were not among this sheet's answers and were left out.");
const only = rs.rsCarryAtBoot(fakeStorage({'cw': JSON.stringify({a: {verdict: 'crosswalk', note: ''}})}), o);
assert.deepEqual([only.state.cards, rs.rsCarryMessage(only)],
                 [{}, "1 earlier verdict was not among this sheet's answers and was left out."]);
''')
    js = MODULE_JS.read_text(encoding='utf-8')
    assert 'verdicts: cfg.verdicts.map((v) => v[0])});' in js[js.index('function rsMount('):]


def test_carry_over_skips_handled_cards_and_writes_only_what_it_carried(tmp_path):
    """Gemini 4 Neon review 2: the legacy key is not read (or counted) for a card an earlier version already
    decided or cleared, nor for one whose earlier verdict was left out as unknown (an older legacy verdict
    would come back under it, and an unknown in both was counted twice). A carry that left everything out
    writes nothing under the page key, so a rebuild with the missing alias still carries."""
    run_node(tmp_path, r'''
const o = {sheet: 's', key: 'reviewsheet:s:new', bindSha: 'B', carryOver: true, legacy: {key: 'cw', shape: 'cw274_v1'},
           order: ['a'], verdicts: CFG.verdicts.map((v) => v[0])};
const T = '2026-12-01T00:00:00.000Z';
const v1 = (a) => JSON.stringify({cards: {a}, bind_sha: 'B'});
const unknownLegacy = JSON.stringify({a: {verdict: 'crosswalk', note: ''}});
let c = rs.rsCarryAtBoot(fakeStorage({cw: unknownLegacy, 'reviewsheet:s:v1': v1({verdict: 'level', note: '', rated_at: T})}), o);
assert.deepEqual([c.state.cards.a.verdict, c.dropped], ['level', 0]);            // decided earlier: legacy not counted
c = rs.rsCarryAtBoot(fakeStorage({cw: unknownLegacy, 'reviewsheet:s:v1': v1({verdict: null, note: '', rated_at: T})}), o);
assert.deepEqual([c.state.cards.a.verdict, c.dropped], [null, 0]);               // cleared earlier: same
c = rs.rsCarryAtBoot(fakeStorage({cw: unknownLegacy, 'reviewsheet:s:v1': v1({verdict: 'crosswalk', note: '', rated_at: T})}), o);
assert.equal(c.dropped, 1);                                                       // unknown in both: once
c = rs.rsCarryAtBoot(fakeStorage({cw: JSON.stringify({a: {verdict: 'level', note: '', rated_at: '2026-11-01T00:00:00Z'}}),
                                  'reviewsheet:s:v1': v1({verdict: 'retired', note: 'hm', rated_at: T})}), o);
assert.deepEqual([c.state.cards.a, c.fromLegacy, c.dropped],
                 [{verdict: null, note: 'hm', looked_around: false}, 0, 1]);     // older legacy verdict stays out
const only = rs.rsCarryAtBoot(fakeStorage({cw: unknownLegacy}), o);
assert.equal(rs.rsCarryWrites(only), false);
assert.equal(rs.rsCarryWrites(c), true);
assert.equal(rs.rsCarryWrites(rs.rsCarryAtBoot(fakeStorage({'reviewsheet:s:v1': JSON.stringify({cards: {}, review_notes: {summary: 'x'}, bind_sha: 'B'})}), o)), true);
''')
    js = MODULE_JS.read_text(encoding='utf-8')
    mount = js[js.index('function rsMount('):]
    assert re.search(r'if \(rsCarryWrites\(c\)\) \{[\s\S]{0,300}?ls\.setItem\(key, JSON\.stringify\(first\)\)', mount)


def test_no_bind_means_no_carry_over(tmp_path):
    """Without a bind the card id alone would match (c001 on a re-sampled page is another item), so nothing
    is carried from earlier versions; the legacy import, asked for by key, still runs."""
    run_node(tmp_path, r'''
const st = fakeStorage({'reviewsheet:s:old': JSON.stringify({cards: {c001: {verdict: 'level'}}, bind_sha: null}),
                        'cw': JSON.stringify({c002: {verdict: 'level', note: ''}})});
const o = {sheet: 's', key: 'reviewsheet:s:new', bindSha: null, carryOver: true, legacy: null, order: ['c001', 'c002']};
assert.equal(rs.rsCarryAtBoot(st, o), null);
assert.deepEqual(Object.keys(rs.rsCarryAtBoot(st, Object.assign({}, o, {legacy: {key: 'cw', shape: 'cw274_v1'}})).state.cards), ['c002']);
''')


def test_verdict_input_lockout(tmp_path):
    """A verdict moves on to the next card, so a second click of a double-click, or a held Enter on a
    zoom-view verdict button (one click per key repeat), rated the next cards too (seen in headless Chrome:
    c1..c4 all yes). The fix is the DC G2 stage-2 rule (#246): verdict clicks and keys are ignored for
    input_lock_ms (default 400, 0 off) after each card is shown, and a repeated verdict key never counts.
    It replaces the detail > 1 guard, which also dropped deliberate clicks the OS counted as a multi-click.
    Also: a remembered Hide decided is named in the carry banner, and a clean-only sheet's m key acts in
    the zoom view only."""
    run_node(tmp_path, r'''
assert.equal(rs.RS_INPUT_LOCK_MS, 400);
assert.equal(rs.rsVerdictInputIgnored(1000, 1400, false), true);    // inside the lockout
assert.equal(rs.rsVerdictInputIgnored(1400, 1400, false), false);   // at its end: counts
assert.equal(rs.rsVerdictInputIgnored(5000, 1400, false), false);   // a click whatever its detail
assert.equal(rs.rsVerdictInputIgnored(5000, 1400, true), true);     // key repeat
assert.equal('rsRepeatClick' in rs, false);
''')
    js = MODULE_JS.read_text(encoding='utf-8')
    mount = js[js.index('function rsMount('):]
    assert 'e.detail' not in mount and 'rsRepeatClick' not in js
    # both verdict click handlers check the lockout before rating
    assert len(re.findall(r"if \(verdictLocked\(false\)\) return;\n\s+(?:const id = zoomId;\n\s+)?rate\(", mount)) == 2
    # digit keys check it too, and a held Enter / Space on a verdict button is swallowed
    assert "(a.type === 'rate' || a.type === 'clear') && verdictLocked(e.repeat)" in mount
    assert "e.repeat && (e.key === 'Enter' || e.key === ' ') && t.closest && t.closest('button[data-verdict], .rs-imgbtn, #rs-export')" in mount
    # the lockout starts when a card is shown: zoom view on a new card, its image loaded, a grid card focused
    for fn in ('function openZoom(', 'function focusCard('):
        body = mount[mount.index(fn):]
        assert 'lockInput()' in body[:body.index('\n  }\n')], fn
    assert "zimg.addEventListener('load', () => {" in mount and 'lockOnLoad' in mount
    assert 'Hide decided is on, so those cards are hidden' in mount
    assert 'marks: !!(cfg.marks || (cfg.clean && dialog.open))' in mount
    # a build option, recorded in the page config
    assert _cfg(sheet())['inputLockMs'] == 400
    assert _cfg(sheet(input_lock_ms=0))['inputLockMs'] == 0
    for bad in (-1, 1.5, True, '400'):
        with pytest.raises(ValueError):
            sheet(input_lock_ms=bad)



def test_views_card_data_uri_is_read_back_from_photo_one():
    """Not a bug (Gemini 4 Neon's blocking 1 did not reproduce): photo 1 of a views card keeps the plain
    img-<id>, so rsMount's read-back of a data: URI card image finds it (page boots in headless Chrome)."""
    data1, data2 = ('data:image/png;base64,' + ch * 400 for ch in 'AB')
    page = sheet(cards=[{'id': 'a', 'label': 'A', 'views': [{'img': data1, 'alt': 'p', 'caption': 'c'},
                                                            {'img': data2, 'alt': 'q', 'caption': 'd'}]}])
    assert f'id="img-a" src="{data1}"' in page
    assert f'id="{rs.view_dom_id("img-", "a", 2)}" src="{data2}"' in page and rs.view_dom_id('img-', 'a', 2) == 'img-a~2'
    a = _cfg(page)['cards'][0]
    assert 'img' not in a and all('img' not in v for v in a['views'])
