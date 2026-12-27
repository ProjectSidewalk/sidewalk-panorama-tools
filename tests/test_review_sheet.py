"""The shared review-sheet module (#222): sidewalk_panorama_tools/review_sheet.py, its
_review_sheet/review_sheet.js and page template, plus the vendored Project Sidewalk image-adjustment
class. Moved from sidewalk-auto-labeler at 43debb8 (#276); issue numbers below are that repo's.

The JS tests run the module's pure functions under node; there is no DOM stub (the page's
wiring is driven in headless Chrome by test_review_sheet_browser.py). Without node they
skip locally and fail under CI.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ASSETS = REPO / 'sidewalk_panorama_tools' / '_review_sheet'
VENDOR = ASSETS / 'vendor' / 'PanoImageAdjustments.js'
MODULE_JS = ASSETS / 'review_sheet.js'
# SidewalkWebpage frontend/js/common/PanoImageAdjustments.js at develop 3d9d1c4, the file as PS has it.
PS_SHA256 = '6c104a3bd29845d720eb301285e69bdf7ca076f8dc05bb1179e2e2fe745b638e'
VENDOR_HEADER_LINES = 2


def test_vendored_adjustments_are_ps_bytes():
    """1. The vendored class is PS's file plus a two-line header, byte for byte."""
    raw = VENDOR.read_bytes()
    body = raw.split(b'\n', VENDOR_HEADER_LINES)[VENDOR_HEADER_LINES]
    got = hashlib.sha256(body).hexdigest()
    assert got == PS_SHA256, (
        f'sidewalk_panorama_tools/_review_sheet/vendor/PanoImageAdjustments.js (minus its {VENDOR_HEADER_LINES}-line header) hashes to '
        f'{got}, not PS\'s {PS_SHA256}. Re-vendor by copying SidewalkWebpage '
        'frontend/js/common/PanoImageAdjustments.js unchanged under the header, and check line endings: '
        'the file must be LF (.gitattributes: sidewalk_panorama_tools/_review_sheet/** -text); a CRLF checkout changes the hash.')
    assert b'\r' not in raw


from sidewalk_panorama_tools import review_sheet as rs  # noqa: E402

NODE = shutil.which('node')


def run_node(tmp_path, body):
    """Runs body under node with the module as `rs` and node's strict assert as `assert`.
    Without node: skip locally, fail under CI (the node tests are the module's only check)."""
    if NODE is None:
        if os.environ.get('CI'):
            pytest.fail('node is required under CI for the review-sheet tests')
        pytest.skip('node not installed')
    p = tmp_path / 't.js'
    p.write_text(f"const rs = require({str(MODULE_JS)!r});\nconst assert = require('assert').strict;\n"
                 + FAKE_STORAGE + body, encoding='utf-8')
    r = subprocess.run([NODE, str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


# A Map-backed Storage; `failSet` / `failGet` make writes / reads throw (quota, blocked).
FAKE_STORAGE = r'''
function fakeStorage(init) {
  const m = new Map(Object.entries(init || {}));
  return {failSet: false, failGet: false, failSetKey: null,
    getItem(k) { if (this.failGet) throw new Error('blocked'); return m.has(k) ? m.get(k) : null; },
    setItem(k, v) { if (this.failSet || (this.failSetKey && k.includes(this.failSetKey))) throw new Error('quota'); m.set(k, String(v)); },
    removeItem(k) { m.delete(k); }, key(i) { return [...m.keys()][i] ?? null; }, get length() { return m.size; },
    dump() { return Object.fromEntries(m); }};
}
const CFG = {question: 'is it level?', verdicts: [['level', 'level'], ['slight_tilt', 'slight tilt'],
             ['strong_tilt', 'strong tilt'], ['cant_tell', "can't tell"]]};
'''


def test_items_sha_and_pano_script():
    """2. items_sha is order-insensitive and numeric and string ids agree; pano_script
    refuses an id that could break out of its JS string or path."""
    assert rs.items_sha(['b', 'a', 'c']) == rs.items_sha(['c', 'b', 'a'])
    assert rs.items_sha([1, 2]) == rs.items_sha(['2', '1'])
    assert rs.items_sha(['a']) != rs.items_sha(['a', 'b'])
    assert re.fullmatch(r'[0-9a-f]{16}', rs.items_sha(['x']))
    js = rs.pano_script('abc_1.2', b'\xff\xd8')
    assert js.startswith('window.PANO = window.PANO || {}; window.PANO["abc_1.2"] = "data:image/jpeg;base64,/9g=";')
    for bad in ('a"b', '../x', 'a b', '', 'a</script>', 'a:b', None, '__proto__', '..'):   # N8, N16
        with pytest.raises(ValueError):
            rs.pano_script(bad, b'')


def test_bootstrap_and_update(tmp_path):
    """3. Unreadable state is backed up before any write, and nothing is written when the
    backup fails; two writers keep both cards; a throwing storage reports failure; the
    orphan scan lists other item lists and backups."""
    run_node(tmp_path, r'''
const K = rs.rsStateKey('tilt', 'aaaa');
for (const bad of ['{not json', '[1,2]', '"str"', 'null', '{"cards": [1]}', '{"cards": {"p": 3}}']) {
  const st = fakeStorage({[K]: bad});
  const b = rs.rsBootstrap(st, K, 'T1');
  assert.equal(b.writable, true);
  assert.equal(b.backupKey, K + ':corrupt-T1');
  assert.equal(st.dump()[K + ':corrupt-T1'], bad);                 // the original, byte for byte
  assert.deepEqual(JSON.parse(st.dump()[K]), {cards: {}, review_notes: {summary: ''}});
  const st2 = fakeStorage({[K]: bad}); st2.failSetKey = ':corrupt-';
  const b2 = rs.rsBootstrap(st2, K, 'T1');
  assert.equal(b2.writable, false); assert.equal(b2.error, 'backup-failed');
  assert.deepEqual(st2.dump(), {[K]: bad});                         // nothing written
}
// unreadable value met by an update (another tab wrote it): backed up before the write
const st3 = fakeStorage({[K]: '{oops'});
const r3 = rs.rsUpdate(st3, K, [{type: 'note', id: 'p', text: 'n'}], rs.rsEmptyState(), 'T2');
assert.equal(r3.ok, true); assert.equal(st3.dump()[K + ':corrupt-T2'], '{oops');
const st3b = fakeStorage({[K]: '{oops'}); st3b.failSetKey = ':corrupt-';
assert.equal(rs.rsUpdate(st3b, K, [], rs.rsEmptyState(), 'T2').ok, false);
assert.deepEqual(st3b.dump(), {[K]: '{oops'});
// a readable value, later-version fields kept
const st4 = fakeStorage({[K]: JSON.stringify({cards: {p: {verdict: 'level', note: '', looked_around: true}}, extra: 1})});
const b4 = rs.rsBootstrap(st4, K, 'T');
assert.equal(b4.state.cards.p.verdict, 'level'); assert.equal(b4.state.extra, 1); assert.equal(b4.backupKey, null);
// two tabs on one storage, each holding a stale in-memory state: both cards survive
const st5 = fakeStorage();
const tabA = rs.rsBootstrap(st5, K, 'T').state, tabB = rs.rsBootstrap(st5, K, 'T').state;
rs.rsUpdate(st5, K, [{type: 'rate', id: 'a', verdict: 'level'}], tabA, 'T');
rs.rsUpdate(st5, K, [{type: 'rate', id: 'b', verdict: 'strong_tilt'}], tabB, 'T');
assert.deepEqual(Object.keys(JSON.parse(st5.dump()[K]).cards).sort(), ['a', 'b']);
// a throwing storage: failure reported, the change still returned for the page to show
for (const mode of ['failSet', 'failGet']) {
  const st6 = fakeStorage(); st6[mode] = true;
  const r6 = rs.rsUpdate(st6, K, [{type: 'rate', id: 'a', verdict: 'level'}], rs.rsEmptyState(), 'T');
  assert.equal(r6.ok, false); assert.equal(r6.state.cards.a.verdict, 'level');
}
const st7 = fakeStorage(); st7.failGet = true;
assert.equal(rs.rsBootstrap(st7, K, 'T').error, 'unavailable');
assert.equal(rs.rsBootstrap(null, K, 'T').writable, false);
// orphans: another item list (2 decided), a backup, other sheets and the adjust key ignored
const st8 = fakeStorage({[K]: '{}',
  'reviewsheet:tilt:bbbb': JSON.stringify({cards: {x: {verdict: 'level'}, y: {verdict: null}, z: {verdict: 'cant_tell'}}}),
  ['reviewsheet:tilt:aaaa:corrupt-2026-12-11T10:00:00.000Z']: '{bad',
  'reviewsheet:tilt_other:cccc': '{}', 'reviewsheet-adjust:tilt': '{}', 'ns220-review-sheet': '{}'});
const o = rs.rsOrphans(st8, 'tilt', K);
assert.deepEqual(o.map(x => [x.key, x.backup, x.decided]),
  [['reviewsheet:tilt:aaaa:corrupt-2026-12-11T10:00:00.000Z', true, null], ['reviewsheet:tilt:bbbb', false, 2]]);
assert.equal(o[0].raw, '{bad');
// S5: nothing stored (cleared by another tab): the in-memory state is the base, not empty
const st10 = fakeStorage();
const mem10 = rs.rsApply(rs.rsEmptyState(), {type: 'rate', id: 'old', verdict: 'level'});
assert.deepEqual(Object.keys(rs.rsUpdate(st10, K, [{type: 'note', id: 'n', text: 'x'}], mem10, 'T').state.cards).sort(), ['n', 'old']);
''')


def test_failed_saves_lose_nothing(tmp_path):
    """Review B2 (and G1, G5, N1, N22): after a failed save every unsaved change survives the
    next change, a write that works again, another tab's storage event and the non-writable
    mode; a click's toggle is resolved before it is queued; an unreadable value is backed up once."""
    run_node(tmp_path, r'''
const K = rs.rsStateKey('tilt', 'aaaa');
const lvl = (id) => ({type: 'rate', id, verdict: 'level', toggle: false, adjust: null});
// the review's repro: a stored value, then failing writes
const st = fakeStorage({[K]: JSON.stringify({cards: {a: {verdict: 'level', note: '', looked_around: false}}})});
let mem = rs.rsBootstrap(st, K, 'T').state, pending = [];
st.failSet = true;
for (const id of ['b', 'c']) {
  pending = rs.rsQueue(pending, rs.rsResolve(mem, lvl(id)));
  const r = rs.rsUpdate(st, K, pending, mem, 'T');
  assert.equal(r.ok, false); mem = r.state;
}
assert.deepEqual(Object.keys(mem.cards).sort(), ['a', 'b', 'c']);
// another tab's state arrives meanwhile (G5): replaying pending on it keeps b and c
const incoming = {cards: {a: {verdict: 'level', note: '', looked_around: false}, z: {verdict: 'cant_tell', note: '', looked_around: false}}, review_notes: {summary: ''}};
mem = rs.rsReplay(incoming, pending);
assert.deepEqual(Object.keys(mem.cards).sort(), ['a', 'b', 'c', 'z']);
// storage works again: one write lands everything
st.failSet = false;
pending = rs.rsQueue(pending, rs.rsResolve(mem, lvl('d')));
const ok = rs.rsUpdate(st, K, pending, mem, 'T');
assert.equal(ok.ok, true);
assert.deepEqual(Object.keys(JSON.parse(st.dump()[K]).cards).sort(), ['a', 'b', 'c', 'd']);
// the toggle case: tab 1 clicks level on X and the write fails; tab 2 saves X level; tab 1's
// queued action must still mean level, not clear
let t1 = rs.rsEmptyState(), q = [];
q = rs.rsQueue(q, rs.rsResolve(t1, {type: 'rate', id: 'X', verdict: 'level', toggle: true, adjust: null}));
assert.deepEqual(q, [{type: 'rate', id: 'X', verdict: 'level', adjust: null}]);
const tab2 = rs.rsApply(rs.rsEmptyState(), lvl('X'));
assert.equal(rs.rsReplay(tab2, q).cards.X.verdict, 'level');
assert.equal(rs.rsReplay(rs.rsReplay(tab2, q), q).cards.X.verdict, 'level');     // idempotent
// a click on the chosen verdict resolves to clear (N1: against what the rater sees)
assert.deepEqual(rs.rsResolve(tab2, {type: 'rate', id: 'X', verdict: 'level', toggle: true}), {type: 'clear', id: 'X'});
// the queue keeps one action per card and kind (notes commit per keystroke)
q = [];
for (const t of ['h', 'he', 'hel']) q = rs.rsQueue(q, {type: 'note', id: 'X', text: t});
q = rs.rsQueue(q, lvl('X')); q = rs.rsQueue(q, {type: 'clear', id: 'X'}); q = rs.rsQueue(q, {type: 'summary', text: 's'});
assert.deepEqual(q, [{type: 'note', id: 'X', text: 'hel'}, {type: 'clear', id: 'X'}, {type: 'summary', text: 's'}]);
// non-writable mode (backup failed): nothing is stored, pending holds every change, and a
// storage event's state with pending replayed keeps them all
let nw = rs.rsEmptyState(), nq = [];
for (const id of ['p', 'r']) { nq = rs.rsQueue(nq, rs.rsResolve(nw, lvl(id))); nw = rs.rsReplay(nw, nq); }
nw = rs.rsReplay(incoming, nq);
assert.deepEqual(Object.keys(nw.cards).sort(), ['a', 'p', 'r', 'z']);
// G1/N22: the backup succeeds and the main write fails; later updates reuse that backup
const sb = fakeStorage({[K]: '{bad'});
const realSet = sb.setItem.bind(sb);
sb.setItem = (k, v) => { if (k === K) throw new Error('quota'); realSet(k, v); };
assert.equal(rs.rsBootstrap(sb, K, 'T1').error, 'save-failed');
for (const t of ['T2', 'T3', 'T4']) rs.rsUpdate(sb, K, [lvl('a')], rs.rsEmptyState(), t);
assert.deepEqual(Object.keys(sb.dump()).filter((k) => k.includes(':corrupt-')), [K + ':corrupt-T1']);
''')


def test_apply_and_view(tmp_path):
    """4. Rate, click-again clears, a digit re-rate does not, notes, the adjust stamp only
    off default, the hide passes, and one rsView painting both views."""
    run_node(tmp_path, r'''
let s = rs.rsEmptyState();
const ADJ = {shadows: 40, brightness: 100, contrast: 100};
s = rs.rsApply(s, {type: 'rate', id: 'p:1.x', verdict: 'level', toggle: true, adjust: null});
assert.deepEqual(s.cards['p:1.x'], {verdict: 'level', note: '', looked_around: false});
const s0 = s;
s = rs.rsApply(s, {type: 'rate', id: 'p:1.x', verdict: 'level', toggle: true, adjust: null});
assert.equal(s.cards['p:1.x'].verdict, null);                      // click again clears
assert.equal(s0.cards['p:1.x'].verdict, 'level');                   // input not modified
s = rs.rsApply(s, {type: 'rate', id: 'p:1.x', verdict: 'slight_tilt', toggle: false, adjust: ADJ});
s = rs.rsApply(s, {type: 'rate', id: 'p:1.x', verdict: 'slight_tilt', toggle: false, adjust: ADJ});
assert.equal(s.cards['p:1.x'].verdict, 'slight_tilt');              // a digit never toggles
assert.deepEqual(s.cards['p:1.x'].adjust, ADJ);                     // stamped off default
s = rs.rsApply(s, {type: 'rate', id: 'p:1.x', verdict: 'level', toggle: true, adjust: null});
assert.equal('adjust' in s.cards['p:1.x'], false);                  // re-rated at defaults: gone
s = rs.rsApply(s, {type: 'rate', id: 'p:1.x', verdict: 'level', toggle: false, adjust: ADJ});
s = rs.rsApply(s, {type: 'clear', id: 'p:1.x'});
assert.deepEqual(s.cards['p:1.x'], {verdict: null, note: '', looked_around: false});   // cleared: gone
s = rs.rsApply(s, {type: 'note', id: 'q', text: 'horizon off'});
s = rs.rsApply(s, {type: 'looked', id: 'q'});
s = rs.rsApply(s, {type: 'rate', id: 'q', verdict: 'strong_tilt', toggle: true, adjust: ADJ});
s = rs.rsApply(s, {type: 'summary', text: 'fine'});
assert.deepEqual(s.cards.q, {verdict: 'strong_tilt', note: 'horizon off', looked_around: true, adjust: ADJ});
assert.equal(s.review_notes.summary, 'fine');
assert.throws(() => rs.rsApply(s, {type: 'bogus', id: 'q'}));
// hide passes: decided cards when on, none when off
const order = ['p:1.x', 'q', 'r'];
assert.deepEqual(rs.rsHidePass(s, order, true), ['q']);
assert.deepEqual(rs.rsHidePass(s, order, false), []);
// one view, two modes: shared parts agree, view-specific parts differ
const card = {id: 'q', label: 'Card 2', notice: 'heads up'};
const a = rs.rsView(s, card, 'card', CFG), z = rs.rsView(s, card, 'zoom', CFG);
for (const k of ['verdict', 'pressed', 'note', 'notice', 'stateText']) assert.deepEqual(a[k], z[k], k);
assert.equal(a.verdict, 'strong_tilt'); assert.equal(a.note, 'horizon off'); assert.equal(a.notice, 'heads up');
assert.deepEqual(a.pressed, {level: false, slight_tilt: false, strong_tilt: true, cant_tell: false});
assert.equal(a.stateText, 'decided: strong tilt · looked around · rated with image adjustments on');
assert.equal(a.done, true); assert.equal(z.done, undefined);
assert.equal(z.title, 'Card 2: zoom view'); assert.equal(z.legend, 'Card 2: is it level?'); assert.equal(a.title, undefined);
const u = rs.rsView(s, {id: 'r', label: 'Card 3'}, 'card', CFG);
assert.equal(u.stateText, 'undecided'); assert.equal(u.done, false); assert.equal(u.notice, '');
''')


def test_keys_and_next(tmp_path):
    """5. Every key guard: text entry, modifiers, repeat, shortcuts off; a digit never
    clears (only 0 does); Enter only off controls; Esc only with zoom open; next-undecided
    wraps and returns null when all are decided."""
    run_node(tmp_path, r'''
const ctx = {shortcuts: true, zoomOpen: false, current: 'b', verdicts: CFG.verdicts};
const K = (key, extra, c) => rs.rsKeyAction(Object.assign({key, targetTag: 'BUTTON'}, extra), Object.assign({}, ctx, c));
assert.deepEqual(K('1'), {type: 'rate', id: 'b', verdict: 'level', advance: true});
assert.deepEqual(K('4'), {type: 'rate', id: 'b', verdict: 'cant_tell', advance: true});
assert.equal(K('5'), null);                                           // beyond the verdicts
assert.deepEqual(K('0'), {type: 'clear', id: 'b'});
for (const extra of [{ctrlKey: true}, {altKey: true}, {metaKey: true}, {repeat: true},
                     {targetTag: 'TEXTAREA'}, {targetTag: 'INPUT', targetType: 'text'}, {targetTag: 'INPUT', targetType: 'search'},
                     {targetTag: 'SELECT'}, {targetTag: 'DIV', targetEditable: true}]) {
  assert.equal(K('2', extra), null, JSON.stringify(extra));
  assert.equal(K('0', extra), null, JSON.stringify(extra));
}
assert.equal(K('2', {}, {shortcuts: false}), null);
assert.equal(K('Enter', {targetTag: 'DIV'}, {shortcuts: false}), null);
assert.equal(K('2', {}, {current: null}), null);
assert.deepEqual(K('2', {targetTag: 'INPUT', targetType: 'checkbox'}), {type: 'rate', id: 'b', verdict: 'slight_tilt', advance: true});
assert.deepEqual(K('Enter', {targetTag: 'DIV'}), {type: 'open', id: 'b'});
assert.equal(K('Enter', {targetTag: 'BUTTON'}), null);                // the button's own Enter
assert.equal(K('Enter', {targetTag: 'DIV'}, {zoomOpen: true}), null);
assert.deepEqual(K('Escape', {}, {zoomOpen: true}), {type: 'close'});
assert.deepEqual(K('Escape', {targetTag: 'TEXTAREA'}, {zoomOpen: true, shortcuts: false}), {type: 'close'});
assert.equal(K('Escape'), null);
assert.equal(K('ArrowLeft', {}, {zoomOpen: true}), null);             // never a verdict
assert.equal(K('ArrowRight'), null);
// next undecided
let s = rs.rsEmptyState();
const order = ['a', 'b', 'c'];
assert.equal(rs.rsNextUndecided(order, s, null), 'a');
assert.equal(rs.rsNextUndecided(order, s, 'c'), 'a');                // wraps
s = rs.rsApply(s, {type: 'rate', id: 'a', verdict: 'level'});
s = rs.rsApply(s, {type: 'rate', id: 'c', verdict: 'level'});
assert.equal(rs.rsNextUndecided(order, s, 'b'), 'b');                // itself last
assert.equal(rs.rsNextUndecided(order, s, 'c'), 'b');
s = rs.rsApply(s, {type: 'rate', id: 'b', verdict: 'level'});
assert.equal(rs.rsNextUndecided(order, s, 'a'), null);               // all decided
''')


# The NoSidewalk export committed on #221 (docs/nosidewalk-phase0/review_sheet/
# verdicts_<rater>_2026-12-11.json), reduced to its shape: top-level keys in order, and the
# keys of image_adjustments, review_notes and a card.
PINNED_EXPORT_KEYS = ['sheet', 'items_sha256_16', 'exported_at', 'image_adjustments', 'review_notes',
                      'verdicts', 'cards']
PINNED_ADJUSTMENT_KEYS = ['shadows', 'brightness', 'contrast']
PINNED_CARD_KEYS = ['verdict', 'note', 'looked_around']


def test_export_matches_the_pinned_nosidewalk_shape(tmp_path):
    """6. The exact seven keys and card shape of the #221 export; adjust is the only extra."""
    out = run_node(tmp_path, r'''
let s = rs.rsEmptyState();
s = rs.rsApply(s, {type: 'rate', id: 'p1', verdict: 'level', adjust: null});
s = rs.rsApply(s, {type: 'rate', id: 'p2', verdict: 'cant_tell', adjust: {shadows: 40, brightness: 100, contrast: 100}});
s = rs.rsApply(s, {type: 'note', id: 'p3', text: 'later'});
s = rs.rsApply(s, {type: 'summary', text: 'all fine'});
s.cards.stale = {verdict: 'level'};
console.log(JSON.stringify(rs.rsExport(s, {sheet: 'tilt', itemsSha: 'abcd', order: ['p3', 'p2', 'p1', 'p4'],
  adjustments: {shadows: 40, brightness: 100, contrast: 100}, now: '2026-12-11T00:00:00.000Z'})));
''')
    import json
    e = json.loads(out)
    assert list(e) == PINNED_EXPORT_KEYS
    assert list(e['image_adjustments']) == PINNED_ADJUSTMENT_KEYS
    assert e['review_notes'] == {'summary': 'all fine'}                     # review S5
    assert list(e['cards']) == ['p3', 'p2', 'p1']          # page order; untouched and stale cards absent
    assert e['verdicts'] == {'p3': None, 'p2': 'cant_tell', 'p1': 'level'}
    for cid, c in e['cards'].items():
        assert list(c)[:3] == PINNED_CARD_KEYS and set(c) - set(PINNED_CARD_KEYS) <= {'adjust'}, cid
    assert 'adjust' in e['cards']['p2'] and 'adjust' not in e['cards']['p1']
    assert (e['sheet'], e['items_sha256_16'], e['exported_at']) == ('tilt', 'abcd', '2026-12-11T00:00:00.000Z')


VERDICTS = [('level', 'level'), ('slight_tilt', 'slight tilt'), ('strong_tilt', 'strong tilt'),
            ('cant_tell', "can't tell")]


def sheet(cards=None, **kw):
    args = dict(sheet='tilt_check', title='Tilt <check>', intro_html='<p>Rubric</p>', question='is it level?',
                verdicts=VERDICTS, export_name='v.json',
                cards=cards if cards is not None else [{'id': 'p:1.x', 'label': 'Card 1', 'img': 'img/p.jpg', 'alt': 'a pano', 'pano_id': 'p1.x',
                                 'notice': 'note this'},
                                {'id': 7, 'label': 'Card </ScRiPt><!--', 'img': 'img/7.jpg', 'alt': 'x"y'}])
    args.update(kw)
    return rs.build_card_sheet(**args)


def test_rendered_page(tmp_path):
    """7. Unique ids (one with ':' and '.'), every label[for] and every id the JS asks for
    present once, the viewer empty with the controls outside it, escaping, the error paths,
    and node --check on the inline scripts."""
    from html.parser import HTMLParser

    page = sheet()

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids, self.fors, self.stack, self.in_viewer, self.viewer_children = [], [], [], 0, 0
            self.scripts, self.script = [], None

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if self.in_viewer:
                self.viewer_children += 1
            if 'id' in a:
                self.ids.append(a['id'])
            if tag == 'label' and 'for' in a:
                self.fors.append(a['for'])
            if a.get('id') == 'rs-viewer':
                self.in_viewer = 1
            if tag == 'script':
                self.script = ''

        def handle_endtag(self, tag):
            if tag == 'div' and self.in_viewer:
                self.in_viewer = 0
            if tag == 'script' and self.script is not None:
                self.scripts.append(self.script)
                self.script = None

        def handle_data(self, data):
            if self.script is not None:
                self.script += data
            elif self.in_viewer and data.strip():
                self.viewer_children += 1

    p = P()
    p.feed(page)
    assert len(p.ids) == len(set(p.ids)), sorted(i for i in p.ids if p.ids.count(i) > 1)
    assert 'card-p:1.x' in p.ids and 'note-p:1.x' in p.ids and 'card-7' in p.ids
    assert all(f in p.ids for f in p.fors) and 'note-p:1.x' in p.fors
    js = MODULE_JS.read_text(encoding='utf-8')
    static = set(re.findall(r"\$\('([a-z][\w-]*)'\)", js))
    for p_ in ('rs-adj-', 'rs-zadj-'):
        static |= {p_ + k for k in PINNED_ADJUSTMENT_KEYS} | {p_ + k + '-out' for k in PINNED_ADJUSTMENT_KEYS}
        static.add(p_ + 'reset')
    assert len(static) > 30
    for i in static:
        assert p.ids.count(i) == 1, i
    prefixes = set(re.findall(r"\$\('([a-z]+-)' \+ \w+\)", js))
    # 'aside-' is optional (a card's aside_html, #220 stretch sheet); the JS checks it for null
    assert prefixes == {'card-', 'img-', 'note-', 'open-', 'state-', 'aside-'}
    prefixes.discard('aside-')
    for prefix in prefixes:
        for cid in ('p:1.x', '7'):
            assert p.ids.count(prefix + cid) == 1, prefix + cid
    assert p.viewer_children == 0
    stage = page[page.index('class="rs-stage"'):page.index('id="rs-zoom-status"')]
    assert 'id="rs-viewer"' in stage and 'id="rs-zoom-img"' in stage
    assert 'rs-zoom-verdicts' not in stage and 'rs-zoom-note' not in stage
    # escaping: the hostile label never closes a tag or opens a comment, as HTML or inside the config
    assert '</ScRiPt>' not in page and '<!--' not in page.split('<html')[1]
    assert 'Card &lt;/ScRiPt&gt;&lt;!--' in page and 'alt="x&quot;y"' in page
    assert '<title>Tilt &lt;check&gt;</title>' in page and '<p>Rubric</p>' in page
    assert '__RS_' not in page
    # every escaped sink (review S5): notice, question, verdict labels, image src
    evil = '<b x="1">&'
    hostile = sheet(question=evil, verdicts=[('level', evil), ('cant_tell', 'ct')],
                    cards=[{'id': 'h', 'label': 'H', 'img': 'img/a".jpg', 'alt': 'a', 'notice': evil}])
    body = hostile.split('<script>')[0]
    assert '<b x=' not in body and 'src="img/a&quot;.jpg"' in body
    assert body.count('&lt;b x=&quot;1&quot;&gt;&amp;') >= 3                 # legend, notice, button label
    # error paths
    ok = {'id': 'a', 'label': 'A', 'img': 'i.jpg', 'alt': 'alt'}
    bad_calls = [dict(cards=[dict(ok, alt='')]), dict(cards=[ok, dict(ok, id='a')]),
                 dict(cards=[dict(ok, id=1), dict(ok, id='1')]), dict(cards=[dict(ok, id='a b')]),
                 dict(cards=[dict(ok, pano_id='x"y')]), dict(verdicts=VERDICTS[:1]),
                 dict(verdicts=[('Level', 'x'), ('b', 'y')]),   # ten or more answers are allowed since #276 commit 4
                 dict(verdicts=[('a', 'x'), ('a', 'y')]), dict(sheet='Tilt Check'), dict(cards=[])]
    for kw in bad_calls:
        with pytest.raises(ValueError):
            sheet(**kw)
    # the inline scripts parse
    if NODE is None:
        if os.environ.get('CI'):
            pytest.fail('node is required under CI')
        pytest.skip('node not installed')
    assert len(p.scripts) == 3
    f = tmp_path / 'inline.js'
    f.write_text('\n;\n'.join(p.scripts), encoding='utf-8')
    r = subprocess.run([NODE, '--check', str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_page_steps_are_pure_and_pinned(tmp_path):
    """Review 2 R5 (+R3, R4, R6, G6): the page's own commit step, storage-event step, key
    target and close focus run here, not re-enacted by hand."""
    run_node(tmp_path, r'''
const K = rs.rsStateKey('tilt', 'aaaa');
const lvl = (id) => ({type: 'rate', id, verdict: 'level', toggle: true, adjust: null});
// rsCommit: failing writes keep every change, recovery lands them and says so
const st = fakeStorage({[K]: JSON.stringify({cards: {a: {verdict: 'level', note: '', looked_around: false}}})});
let m = {state: rs.rsBootstrap(st, K, 'T').state, pending: [], writable: true, saveFailed: false};
st.failSet = true;
m = rs.rsCommit(m, lvl('b'), st, K, 'T'); assert.equal(m.failedNow, true); assert.equal(m.pending.length, 1);
m = rs.rsCommit(m, lvl('c'), st, K, 'T'); assert.equal(m.failedNow, false); assert.equal(m.pending.length, 2);
assert.deepEqual(Object.keys(m.state.cards).sort(), ['a', 'b', 'c']);
// another tab's write meanwhile: unsaved b and c stay on top
const inc = JSON.stringify({cards: {z: {verdict: 'cant_tell', note: '', looked_around: false}}});
m.state = rs.rsOnStorage(inc, m.pending);
assert.deepEqual(Object.keys(m.state.cards).sort(), ['b', 'c', 'z']);
assert.equal(rs.rsOnStorage('{bad', m.pending), null); assert.equal(rs.rsOnStorage(null, m.pending), null);
st.failSet = false;
m = rs.rsCommit(m, lvl('d'), st, K, 'T');
assert.equal(m.recovered, true); assert.deepEqual(m.pending, []);
assert.deepEqual(Object.keys(JSON.parse(st.dump()[K]).cards).sort(), ['a', 'b', 'c', 'd']);
// not writable: nothing stored, the queue kept for storage events
let nw = {state: rs.rsEmptyState(), pending: [], writable: false, saveFailed: true};
nw = rs.rsCommit(nw, lvl('p'), st, K, 'T'); nw = rs.rsCommit(nw, lvl('q'), st, K, 'T');
assert.equal(nw.pending.length, 2);
assert.deepEqual(Object.keys(rs.rsOnStorage(inc, nw.pending).cards).sort(), ['p', 'q', 'z']);
// a click on the chosen verdict clears; a digit (toggle false) never does; the stamp follows
assert.equal(rs.rsCommit(m, lvl('d'), st, K, 'T').state.cards.d.verdict, null);
const digit = {type: 'rate', id: 'd', verdict: 'level', toggle: false, adjust: {shadows: 40, brightness: 100, contrast: 100}};
assert.deepEqual(rs.rsResolve(m.state, digit), {type: 'rate', id: 'd', verdict: 'level', adjust: digit.adjust});
assert.equal(rs.rsCommit(m, digit, st, K, 'T').state.cards.d.adjust.shadows, 40);
// key target: zoom card, else the focused shown card, else none
assert.equal(rs.rsKeyTarget({zoomOpen: true, zoomId: 'z', focusCardId: 'a', focusCardHidden: false}), 'z');
assert.equal(rs.rsKeyTarget({zoomOpen: false, zoomId: null, focusCardId: 'a', focusCardHidden: false}), 'a');
assert.equal(rs.rsKeyTarget({zoomOpen: false, zoomId: null, focusCardId: 'a', focusCardHidden: true}), null);
assert.equal(rs.rsKeyTarget({zoomOpen: false, zoomId: null, focusCardId: null, focusCardHidden: false}), null);
// the close steps run once per closing: not again once they have cleared zoomId, nor while the view is open again
assert.equal(rs.rsCloseDue({open: false, zoomId: 'z'}), true);
assert.equal(rs.rsCloseDue({open: false, zoomId: null}), false);
assert.equal(rs.rsCloseDue({open: true, zoomId: 'z'}), false);
// close focus (R3): Export only after the last rating, not on closing a re-opened card
const all = rs.rsApply(rs.rsApply(rs.rsEmptyState(), lvl('a')), lvl('b'));
assert.equal(rs.rsCloseFocus('a', false, all, ['a', 'b'], new Set()), 'open-a');
assert.equal(rs.rsCloseFocus('b', true, all, ['a', 'b'], new Set()), 'rs-export');
const one = rs.rsApply(rs.rsEmptyState(), lvl('a'));
assert.equal(rs.rsCloseFocus('a', false, one, ['a', 'b'], new Set(['a'])), 'open-b');
assert.equal(rs.rsCloseFocus('a', false, all, ['a', 'b'], new Set(['a', 'b'])), 'rs-next');
// looked-around keys (R4)
for (const k of ['ArrowLeft', '+', '-', 'w']) assert.equal(rs.rsIsLookKey(k), true, k);
for (const k of ['Tab', 'Shift', '1', 'Escape', 'Enter']) assert.equal(rs.rsIsLookKey(k), false, k);
// level grid holds pitch at 0 only while shown (closing check 1)
assert.equal(rs.rsHeldPitch(true, true, 4.2), 0); assert.equal(rs.rsHeldPitch(true, true, -0.1), 0);
assert.equal(rs.rsHeldPitch(true, true, 0), null); assert.equal(rs.rsHeldPitch(true, false, 4.2), null);
assert.equal(rs.rsHeldPitch(false, true, 4.2), null);
// rsBackup (R6, G6): a different value gets a new key, even in the same millisecond
const sb = fakeStorage();
assert.equal(rs.rsBackup(sb, K, '{one', 'T1'), K + ':corrupt-T1');
assert.equal(rs.rsBackup(sb, K, '{one', 'T2'), K + ':corrupt-T1');
assert.equal(rs.rsBackup(sb, K, '{two', 'T1'), K + ':corrupt-T1-2');
assert.equal(sb.dump()[K + ':corrupt-T1'], '{one');
''')


def test_reference_section_and_template_attributes():
    """The rater's reference examples (an optional, collapsible, open section that does not touch
    the item list or key), review 2 R6's template attributes and build_card_sheet guards."""
    plain = sheet()
    ref = sheet(reference_html='<p>ROLL <img src="r.jpg" alt="rolled 5 degrees"></p>', reference_title='What tilt <looks>')
    assert '<details class="rs-panel rs-reference" open>' in ref and '<summary>What tilt &lt;looks&gt;</summary>' in ref
    assert '<details class="rs-panel rs-reference"' not in plain
    cfg = lambda h: h.split('rsMount(')[-1]                                     # noqa: E731
    # same items, same key; only the export's rubric records the reference section (#276 in panorama-tools)
    nofields = lambda h: {k: v for k, v in json.loads(cfg(h).rsplit(');', 1)[0]).items() if k != 'exportFields'}  # noqa: E731
    assert nofields(plain) == nofields(ref)
    assert json.loads(cfg(plain).rsplit(');', 1)[0])['exportFields'] != json.loads(cfg(ref).rsplit(');', 1)[0])['exportFields']
    grid = sheet(level_grid=True, card_min_px=1280)
    assert '"levelGrid": false' in plain and '"levelGrid": true' in grid
    assert 'minmax(min(460px, 100%), 1fr)' in plain and 'minmax(min(1280px, 100%), 1fr)' in grid
    assert '<div id="rs-levelgrid" class="rs-levelgrid" aria-hidden="true" hidden></div>' in grid
    assert json.loads(cfg(grid).rsplit(');', 1)[0])['itemsSha'] == json.loads(cfg(plain).rsplit(');', 1)[0])['itemsSha']
    assert plain.count('aria-live="off"') == 6 and 'id="rs-zoom-status" class="rs-status" role="status"' in plain
    assert '<button type="button" id="rs-zoom-close" style="margin-left:auto">Close (Esc)</button>' in plain
    ok = {'id': 'a', 'label': 'A', 'img': 'i.jpg', 'alt': 'alt'}
    for kw in (dict(cards=(c for c in [])), dict(cards=[dict(ok, id=None)]), dict(cards=[dict(ok, pano_id='a:b')]),
               dict(cards=[dict(ok, id='toString')])):
        with pytest.raises(ValueError):
            sheet(**kw)


def test_verdict_aliases_restore_and_export(tmp_path):
    """A sheet whose verdicts changed after rating began (#223, a binary task): stored work
    reads through the aliases, keeps verdict_was until re-rated, saves and exports new values
    only, and the export records the map. Without aliases nothing changes."""
    run_node(tmp_path, r'''
const K = rs.rsStateKey('tilt', 'aaaa');
const A = {level: 'fine', slight_tilt: 'fine', strong_tilt: 'tilted', cant_tell: 'cant_tell'};
const old = {cards: {a: {verdict: 'level', note: 'n', looked_around: true}, b: {verdict: 'slight_tilt', note: '', looked_around: false},
                     c: {verdict: 'strong_tilt', note: '', looked_around: true}, d: {verdict: 'cant_tell', note: 'dark', looked_around: false},
                     e: {verdict: null, note: 'x', looked_around: false}}, review_notes: {summary: ''}};
const st = fakeStorage({[K]: JSON.stringify(old)});
const boot = rs.rsBootstrap(st, K, 'T', A);
const v = (s) => Object.fromEntries(Object.entries(s.cards).map(([k, c]) => [k, [c.verdict, c.verdict_was]]));
assert.deepEqual(v(boot.state), {a: ['fine', 'level'], b: ['fine', 'slight_tilt'], c: ['tilted', 'strong_tilt'],
                                 d: ['cant_tell', undefined], e: [null, undefined]});
assert.equal(boot.backupKey, null);
assert.deepEqual(rs.rsParse(JSON.stringify(old)).cards.a.verdict, 'level');            // no aliases: unchanged
// a save writes new values; re-rating a card drops its verdict_was; storage events alias too
let m = {state: boot.state, pending: [], writable: true, saveFailed: false, aliases: A};
m = rs.rsCommit(m, {type: 'rate', id: 'b', verdict: 'tilted', toggle: false, adjust: null}, st, K, 'T');
const saved = JSON.parse(st.dump()[K]).cards;
assert.equal(saved.a.verdict, 'fine'); assert.equal(saved.a.verdict_was, 'level');
assert.equal(saved.b.verdict, 'tilted'); assert.equal(saved.b.verdict_was, undefined);
assert.equal(rs.rsOnStorage(JSON.stringify(old), [], A).cards.c.verdict, 'tilted');
assert.equal(rs.rsUpdate(fakeStorage({[K]: JSON.stringify(old)}), K, [], rs.rsEmptyState(), 'T', A).state.cards.a.verdict, 'fine');
// export: new values only, the map recorded, verdict_was on the aliased cards
const out = rs.rsExport(m.state, {sheet: 'tilt', itemsSha: 'aaaa', order: ['a', 'b', 'c', 'd', 'e'], adjustments: {},
                                  now: 'T', verdictAliases: A});
assert.deepEqual(out.verdicts, {a: 'fine', b: 'tilted', c: 'tilted', d: 'cant_tell', e: null});
assert.deepEqual(out.verdict_aliases, A);
assert.equal(out.cards.a.verdict_was, 'level'); assert.equal(out.cards.b.verdict_was, undefined);
assert.equal(out.cards.d.verdict_was, undefined);
for (const c of Object.values(out.cards)) assert.ok(!Object.keys(A).includes(c.verdict) || c.verdict === 'cant_tell');
assert.equal('verdict_aliases' in rs.rsExport(m.state, {sheet: 't', itemsSha: 'a', order: [], adjustments: {}, now: 'T'}), false);
// earlier work under another key is counted through the aliases too
const so = fakeStorage({[rs.rsStateKey('tilt', 'old1')]: JSON.stringify(old)});
assert.equal(rs.rsOrphans(so, 'tilt', K, A)[0].decided, 4);
''')
    with pytest.raises(ValueError):
        sheet(verdict_aliases={'level': 'nonexistent'})
    page = sheet(verdicts=[('fine', 'Looks fine', 'upright <b>'), ('tilted', 'Tilted')], verdict_aliases={'level': 'fine'})
    assert '<span class="rs-hint"><span class="rs-sr">: </span>upright &lt;b&gt;</span>' in page
    assert '"verdictAliases": {"level": "fine"}' in page and '"verdicts": [["fine", "Looks fine"], ["tilted", "Tilted"]]' in page


# --- #220 stretch sheet additions: views, marks, pins, aside, bind, export meta ---------------

def views_card(cid='c1', n=3, **extra):
    views = [{'img': f'img/{cid}_{k}.jpg', 'alt': f'Photo {k} alt', 'caption': f'aimed {k} m after A',
              'pano_id': f'{cid}_1', 'yaw': -10.0 * k, 'pitch': -20.0,
              'marks': [{'kind': 'polyline', 'points': [[10, 80], [40, 60]], 'role': 'line'},
                        {'kind': 'label', 'x': 25, 'y': 40, 'text': 'A<'}] if k == 1 else [],
              'pins': [{'yaw': 12.5, 'pitch': -5, 'text': 'B, 14 m'}]} for k in range(1, n + 1)]
    return dict({'id': cid, 'label': f'Card {cid}', 'views': views,
                 'aside_html': '<svg role="img" aria-label="map"><line data-rs-view="1"/></svg>'}, **extra)


def test_views_card_renders_with_alt_captions_and_marks(tmp_path):
    """A card with `views` renders every photo, in order, with its alt text, a numbered badge, its
    caption (tied to the button by aria-describedby), the marks overlay and the aside; ids stay
    unique across cards; and the config carries no marks or aside (the static HTML holds them).
    Kills: photos out of order, a missing caption or alt, photo k > 1 reusing photo 1's ids,
    marks or the aside duplicated into the config, an unescaped mark label."""
    from html.parser import HTMLParser
    page = sheet(cards=[views_card('c1'), views_card('c2', n=2), {'id': 'c3', 'label': 'C', 'img': 'i.jpg', 'alt': 'a'}],
                 look_on_demand=True)

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids, self.imgs, self.desc = [], [], {}

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if 'id' in a:
                self.ids.append(a['id'])
            if tag == 'img' and a.get('id', '').startswith('img-'):
                self.imgs.append((a['id'], a['src'], a['alt']))
            if 'aria-describedby' in a:
                self.desc[a['id']] = a['aria-describedby']

    p = P()
    p.feed(page)
    assert len(p.ids) == len(set(p.ids))
    assert [i for i in p.imgs if i[0].startswith('img-c1')] == [
        ('img-c1', 'img/c1_1.jpg', 'Photo 1 alt'), ('img-c1~2', 'img/c1_2.jpg', 'Photo 2 alt'),
        ('img-c1~3', 'img/c1_3.jpg', 'Photo 3 alt')]
    assert p.desc['open-c1~2'] == 'cap-c1~2' and 'cap-c1~2' in p.ids
    assert '<figcaption id="cap-c1~3">aimed 3 m after A</figcaption>' in page
    assert page.count('class="rs-badge" aria-hidden="true">2</span>') == 2
    assert page.count('<svg class="rs-marks"') == 2                                  # photo 1 of c1 and of c2
    assert '>A&lt;</text>' in page and 'points="10,80 40,60"' in page
    assert page.count('<div class="rs-aside" id="aside-c1">') == 1
    cfg = json.loads(page.split('rsMount(')[-1].rsplit(');', 1)[0])
    assert cfg['views'] is True and cfg['marks'] is True and cfg['lookOnDemand'] is True
    c1 = cfg['cards'][0]
    assert 'aside_html' not in c1 and all('marks' not in v for v in c1['views'])
    assert c1['views'][1]['pins'] == [{'yaw': 12.5, 'pitch': -5.0, 'text': 'B, 14 m'}]
    assert c1['img'] == 'img/c1_1.jpg'
    plain = json.loads(sheet().split('rsMount(')[-1].rsplit(');', 1)[0])
    assert not {'views', 'marks', 'lookOnDemand', 'exportMeta'} & set(plain)    # other sheets unchanged
    for bad in (dict(views=[]), dict(img='x.jpg'), dict(pano_id='p')):
        with pytest.raises(ValueError):
            sheet(cards=[views_card('c1', **bad)])
    for vbad in ({'alt': ''}, {'img': ''}, {'marks': [{'kind': 'polyline', 'points': [[1, 2]]}]},
                 {'marks': [{'kind': 'polyline', 'points': [[1, 2], [3, 4]], 'role': 'band'}]},
                 {'marks': [{'kind': 'circle'}]}, {'pins': [{'yaw': 1, 'text': ''}]}, {'yaw': 'north'},
                 {'pano_id': 'a:b'}):
        c = views_card('c1')
        c['views'][1] = dict(c['views'][1], **vbad)
        with pytest.raises(ValueError):
            sheet(cards=[c])
    if NODE is None:
        if os.environ.get('CI'):
            pytest.fail('node is required under CI')
        pytest.skip('node not installed')
    scripts = re.findall(r'<script>\n(.*?)</script>', page, flags=re.S)
    f = tmp_path / 'inline.js'
    f.write_text('\n;\n'.join(scripts), encoding='utf-8')
    r = subprocess.run([NODE, '--check', str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_bind_changes_the_items_hash_and_storage_key(tmp_path):
    """bind is mixed into the items hash, so another rater, rubric or image set gets another
    storage key and export hash, and starts empty; without bind the hash is unchanged.
    Kills: bind ignored, bind replacing the ids (two card sets under one bind collide), and a
    changed hash for sheets that pass no bind."""
    ids = ['c001', 'c002']
    legacy = hashlib.sha256(json.dumps(sorted(ids), separators=(',', ':')).encode()).hexdigest()[:16]
    assert rs.items_sha(ids) == legacy == rs.items_sha(ids, bind=None)
    a, b = rs.items_sha(ids, bind='rater=rater1'), rs.items_sha(ids, bind='rater=other')
    assert len({legacy, a, b}) == 3
    assert rs.items_sha(['c001'], bind='rater=rater1') != a
    cfg = lambda h: json.loads(h.split('rsMount(')[-1].rsplit(');', 1)[0])  # noqa: E731
    assert cfg(sheet(bind='x'))['itemsSha'] == rs.items_sha(['p:1.x', '7'], bind='x') != cfg(sheet())['itemsSha']
    run_node(tmp_path, f'''
const st = fakeStorage();
const k1 = rs.rsStateKey('ns', {json.dumps(a)}), k2 = rs.rsStateKey('ns', {json.dumps(b)});
rs.rsUpdate(st, k1, [{{type: 'rate', id: 'c001', verdict: 'level'}}], rs.rsEmptyState(), 'T');
assert.equal(rs.rsBootstrap(st, k1, 'T').state.cards.c001.verdict, 'level');
assert.deepEqual(rs.rsBootstrap(st, k2, 'T').state.cards, {{}});            // another bind starts empty
assert.equal(rs.rsOrphans(st, 'ns', k2)[0].decided, 1);                    // and the earlier work is offered
''')


def test_export_meta_keys_and_view_helpers(tmp_path):
    """export_meta is exported as `meta`, after the seven keys, and is absent without it; the new
    keys (m, [, ], l) act only on sheets that turn them on and keep every old guard; photo steps
    stop at the ends; pins become always-visible labelled hot spots; the marks box fits a contained image.
    Kills: meta dropped or replacing a pinned key, m/[/]/l active on the tilt sheet, a digit
    rule broken by the new keys, a step that wraps or overruns."""
    out = run_node(tmp_path, r'''
let s = rs.rsApply(rs.rsEmptyState(), {type: 'rate', id: 'c1', verdict: 'level'});
const M = {rater: 'rater1', rubric_version: 1, rubric_sha256: 'ab', cards_sha256: 'cd', images_sha256: 'ef', tool_commit: '12'};
const e = rs.rsExport(s, {sheet: 'ns', itemsSha: 'x', order: ['c1'], adjustments: {}, now: 'T', exportMeta: M});
M.rater = 'changed';                                                       // a copy, not a reference
console.log(JSON.stringify(e));
assert.equal('meta' in rs.rsExport(s, {sheet: 'ns', itemsSha: 'x', order: ['c1'], adjustments: {}, now: 'T'}), false);
const base = {shortcuts: true, zoomOpen: true, current: 'c1', verdicts: CFG.verdicts};
const on = Object.assign({}, base, {marks: true, views: true, look: true});
const K = (key, c, extra) => rs.rsKeyAction(Object.assign({key, targetTag: 'DIV'}, extra), c);
for (const k of ['m', '[', ']', 'l']) assert.equal(K(k, base), null, k);  // off unless the sheet turns them on
assert.deepEqual(K('m', on), {type: 'marks'});
assert.deepEqual(K('m', Object.assign({}, on, {zoomOpen: false, current: null})), {type: 'marks'});
assert.deepEqual(K('[', on), {type: 'view', step: -1}); assert.deepEqual(K(']', on), {type: 'view', step: 1});
assert.deepEqual(K('l', on), {type: 'look'});
assert.equal(K('[', Object.assign({}, on, {zoomOpen: false})), null);
assert.equal(K('l', Object.assign({}, on, {zoomOpen: false})), null);
for (const extra of [{targetTag: 'TEXTAREA'}, {ctrlKey: true}, {repeat: true}]) {
  for (const k of ['m', '[', 'l']) assert.equal(K(k, on, extra), null, k + JSON.stringify(extra));
}
assert.equal(K('m', Object.assign({}, on, {shortcuts: false})), null);
assert.deepEqual(K('2', on), {type: 'rate', id: 'c1', verdict: 'slight_tilt', advance: true});
assert.deepEqual([rs.rsStepView(1, 3, -1), rs.rsStepView(1, 3, 1), rs.rsStepView(3, 3, 1)], [1, 2, 3]);
assert.equal(rs.rsViewDomId('img-', 'c2', 1), 'img-c2'); assert.equal(rs.rsViewDomId('open-', 'c2', 3), 'open-c2~3');
const hs = rs.rsHotSpots([{yaw: 3, pitch: -4, text: 'A, 9 m'}]);
assert.deepEqual(hs.map(({createTooltipFunc, ...h}) => h),
                 [{yaw: 3, pitch: -4, type: 'info', cssClass: 'rs-pin', createTooltipArgs: 'A, 9 m'}]);
assert.equal(hs[0].createTooltipFunc, rs.rsPinLabel);
// the label is the pin's text, set as text (never parsed as HTML), and its accessible name (review 1 S7, N6)
const kids = [], attrs = {};
const span = {};
const div = {ownerDocument: {createElement: (t) => Object.assign(span, {tag: t})},
             appendChild: (c) => kids.push(c), setAttribute: (k, v) => { attrs[k] = v; }};
rs.rsPinLabel(div, '<b>B</b>, 14 m');
assert.deepEqual([kids.length, span.tag, span.textContent, 'innerHTML' in span], [1, 'span', '<b>B</b>, 14 m', false]);
assert.deepEqual(attrs, {role: 'img', 'aria-label': '<b>B</b>, 14 m'});
assert.deepEqual(rs.rsHotSpots(undefined), []);
// the look-around opens at the photo's own yaw and pitch, the pitch held level under the grid
const vc = rs.rsViewerConfig({yaw: -37.5, pitch: -20, pins: [{yaw: 1, pitch: 2, text: 'A, 3 m'}]}, 'data:x', false, true);
assert.deepEqual([vc.yaw, vc.pitch, vc.panorama, vc.hotSpots.length], [-37.5, -20, 'data:x', 1]);
assert.equal(rs.rsViewerConfig({yaw: 12, pitch: -20}, 's', true, true).pitch, 0);
assert.equal(rs.rsViewerConfig({}, 's', false, false).yaw, 0);
assert.deepEqual(rs.rsFitBox(200, 100, 50, 50), {left: 50, top: 0, width: 100, height: 100});
assert.deepEqual(rs.rsFitBox(100, 300, 50, 50), {left: 0, top: 100, width: 100, height: 100});
''')
    e = json.loads(out)
    assert list(e) == PINNED_EXPORT_KEYS + ['meta']
    assert e['meta']['rater'] == 'rater1'
    assert '"exportMeta": {"rater": "rater1"}' in sheet(export_meta={'rater': 'rater1'})
    with pytest.raises(ValueError):
        sheet(export_meta=['not', 'a', 'dict'])


def test_zoom_bar_hides_and_look_around_sits_outside_the_photo_steps():
    """Review 1 B1: the zoom view's photo-step bar is hidden on cards without views, which needs a [hidden]
    rule that beats the bar's own display: flex; and Look around is not inside that bar, so hiding the steps
    on a single-image look-on-demand card does not hide it. Kills: the [hidden] rule removed (the steps show
    as two dead buttons on every tilt-sheet card), Look around moved back into the step bar."""
    from html.parser import HTMLParser
    tpl = rs._asset('review_sheet_page.html')
    assert re.search(r'\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}', tpl)

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack, self.parents, self.hidden = [], {}, set()

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if a.get('id'):
                self.parents[a['id']] = [x for x in self.stack if x]
                if 'hidden' in a:
                    self.hidden.add(a['id'])
            if tag not in ('img', 'input', 'br', 'meta', 'link'):
                self.stack.append(a.get('id'))

        def handle_endtag(self, tag):
            if tag not in ('img', 'input', 'br', 'meta', 'link') and self.stack:
                self.stack.pop()

    p = P()
    p.feed(tpl)
    assert 'rs-zoom-viewbar' not in p.parents['rs-look'] and 'rs-zoom-tools' in p.parents['rs-look']
    assert 'rs-zoom-viewbar' in p.parents['rs-view-next']
    assert {'rs-zoom-tools', 'rs-zoom-viewbar', 'rs-look'} <= p.hidden


def test_marks_casing_is_dark_under_every_role():
    """Review 1 S1: each polyline is a casing (rs-mk-case) under a coloured top layer (rs-mk-top); the layer
    class is never a role name, and the CSS colours only the top layer by role. The overlay is hidden from
    screen readers (the caption says what it shows). Kills: role 'line' sharing the top layer's class (its
    casing drawn yellow), the overlay exposed to screen readers."""
    svg = rs._marks_svg([{'kind': 'polyline', 'points': [[1, 2], [3, 4]], 'role': r} for r in rs.MARK_ROLES])
    classes = re.findall(r'<polyline class="([^"]+)"', svg)
    assert classes == [c for r in rs.MARK_ROLES for c in (f'rs-mk-case rs-mk-{r}', f'rs-mk-top rs-mk-{r}')]
    assert 'aria-hidden="true"' in svg.split('>', 1)[0]
    css = rs._asset('review_sheet_page.html')
    for r in rs.MARK_ROLES:                       # a role class is styled only together with the top layer
        for m in re.finditer(rf'\.rs-mk-{r}\b([^{{,]*)', css):
            assert '.rs-mk-top' in m.group(1), m.group(0)
    assert re.search(r'\.rs-marks \.rs-mk-case \{ stroke: #000;', css)


def test_zoom_view_layout_focus_and_look_phases(tmp_path):
    """Review 2 S2, N5, N8: the zoom view's bar visibility, focus target and look-around phases are pure
    functions, so each rule is pinned here. Kills: the tools bar hidden on a single-image look-on-demand
    card (B1's simple fix), the step bar never hidden, the aside only on cards with views (N11), the empty
    stage tabbable (N6), focus not kept on a step or moved to the other step (S6), a hidden control kept
    focused (N8), focus to the empty stage (N6), the close back to photo 1 (N4), a press while loading
    ignored or restarting it, a failed look-around kept in place (N5)."""
    run_node(tmp_path, r'''
const L = (o) => rs.rsZoomLayout(Object.assign({views: false, lookOnDemand: false, lookable: false,
                                                aside: false, caption: false}, o));
// a single-image look-on-demand card: no steps, but Look around and its bar show (B1)
assert.deepEqual(L({lookOnDemand: true, lookable: true}),
                 {viewbar: false, look: true, tools: true, aside: false, caption: false, viewerTab: -1});
// the tilt sheet's shape: nothing in the bar, the stage tabbable (it loads at once)
assert.deepEqual(L({lookable: true, aside: true}),
                 {viewbar: false, look: false, tools: false, aside: true, caption: false, viewerTab: 0});
// several photos: steps, caption, aside; a photo without a panorama has no Look around
assert.deepEqual(L({views: true, lookOnDemand: true, aside: true, caption: true}),
                 {viewbar: true, look: false, tools: true, aside: true, caption: true, viewerTab: -1});
assert.equal(L({lookable: true, caption: true}).caption, false);   // a caption needs views

const F = (o) => rs.rsZoomFocus(Object.assign({keep: true, active: null, unusable: new Set(),
                                               lookOnDemand: true, looking: false}, o));
assert.equal(F({active: 'rs-view-next'}), 'rs-view-next');                          // a step keeps focus
assert.equal(F({active: 'rs-view-next', unusable: new Set(['rs-view-next'])}), 'rs-view-prev');
assert.equal(F({active: 'rs-view-prev', unusable: new Set(['rs-view-prev'])}), 'rs-view-next');
assert.equal(F({active: 'rs-view-next', unusable: new Set(['rs-view-next', 'rs-view-prev'])}), 'rs-zoom-title');
assert.equal(F({active: 'rs-look', unusable: new Set(['rs-look'])}), 'rs-zoom-title');   // hidden (N8)
assert.equal(F({active: 'rs-look'}), 'rs-look');
assert.equal(F({active: 'rs-look', looking: true}), 'rs-look');
assert.equal(F({keep: false, active: 'rs-look'}), 'rs-zoom-title');               // opened from the grid
assert.equal(F({keep: false, looking: true}), 'rs-viewer');
assert.equal(F({keep: false, lookOnDemand: false}), 'rs-viewer');                  // loads at once
assert.equal(F({active: null}), 'rs-zoom-title');

assert.equal(rs.rsCloseView('c002', 'c002', 3), 3);    // back to the photo that opened it (N4)
assert.equal(rs.rsCloseView('c003', 'c002', 3), 1);    // moved on to another card: its first photo

const S = rs.rsLookStep;
assert.deepEqual(S('photo', 'press'), {phase: 'loading', act: 'start'});
assert.deepEqual(S('loading', 'press'), {phase: 'photo', act: 'cancel'});   // a press cancels a pending load
assert.deepEqual(S('look', 'press'), {phase: 'photo', act: 'back'});
assert.deepEqual(S('loading', 'loaded'), {phase: 'look', act: null});
assert.deepEqual(S('photo', 'loaded'), {phase: 'photo', act: null});         // a load after a cancel
assert.deepEqual(S('loading', 'failed'), {phase: 'photo', act: 'drop'});     // the failed viewer goes
assert.deepEqual(S('look', 'failed'), {phase: 'photo', act: 'drop'});
''')


def test_zoom_view_markup_the_focus_rules_rely_on():
    """Review 2 S2: the markup and glue the zoom view's focus and key rules need, pinned where a behaviour
    test would need a browser. Kills: the key named as a lower-case l (S8) in the button, its label or the
    keys help; the zoom heading not focusable (N6's focus target); the photo list losing role=list (N6); the
    highlight drawn as an outline over the focus ring (S6); the pin label CSS removed (S7); a photo step that
    drops keepFocus (S6)."""
    tpl = rs._asset('review_sheet_page.html')
    js = rs._asset('review_sheet.js')
    assert '<button type="button" id="rs-look" hidden>Look around <kbd>L</kbd></button>' in tpl
    assert re.search(r'<h2 id="rs-zoom-title" tabindex="-1"', tpl)
    assert '.rs-view.rs-hl .rs-viewbtn { box-shadow:' in tpl and 'rs-hl .rs-viewbtn { outline' not in tpl
    assert '.pnlm-hotspot-base.rs-pin {' in tpl
    assert "k.textContent = 'L';" in js and "if (k !== zoomK) openZoom(zoomId, k, true);" in js
    views = rs._views_html({'id': 'c1', 'views': [{'img': 'a.jpg', 'alt': 'a', 'caption': 'x', 'marks': []},
                                                  {'img': 'b.jpg', 'alt': 'b', 'caption': '', 'marks': []}]})
    assert '<ol class="rs-views" role="list"' in views
    assert "' <kbd>L</kbd> (with or without Shift)" in Path(rs.__file__).read_text(encoding='utf-8')


def test_click_hide_undo_and_reclick_clear(tmp_path):
    """A verdict click hides its card at once under Hide decided (a re-click that clears it does not);
    re-clicking the chosen verdict clears it; Ctrl+Z / Cmd+Z is undo outside text entry, shortcuts on
    or off; the undo stack restores the verdict fields exactly, survives storage as JSON, lives
    outside the state prefix (never an orphan), and leaves the state key alone."""
    run_node(tmp_path, r'''
let s = rs.rsEmptyState();
// re-click clears
s = rs.rsApply(s, rs.rsResolve(s, {type: 'rate', id: 'a', verdict: 'level', toggle: true}));
assert.equal(s.cards.a.verdict, 'level');
assert.deepEqual(rs.rsResolve(s, {type: 'rate', id: 'a', verdict: 'level', toggle: true}), {type: 'clear', id: 'a'});
// click hide
assert.equal(rs.rsClickHides(s, 'a', true), true);
assert.equal(rs.rsClickHides(s, 'a', false), false);
assert.equal(rs.rsClickHides(s, 'b', true), false);                   // undecided (a cleared re-click) stays
// Ctrl+Z / Cmd+Z
const ctx = {shortcuts: true, zoomOpen: false, current: 'a', verdicts: CFG.verdicts};
const K = (key, extra, c) => rs.rsKeyAction(Object.assign({key, targetTag: 'BUTTON'}, extra), Object.assign({}, ctx, c));
assert.deepEqual(K('z', {ctrlKey: true}), {type: 'undo'});
assert.deepEqual(K('Z', {metaKey: true}), {type: 'undo'});
assert.deepEqual(K('z', {ctrlKey: true}, {shortcuts: false, current: null, zoomOpen: true}), {type: 'undo'});
assert.equal(K('z', {ctrlKey: true, shiftKey: true}), null);           // redo is not ours
assert.equal(K('z', {ctrlKey: true, altKey: true}), null);
assert.equal(K('z', {ctrlKey: true, targetTag: 'TEXTAREA'}), null);   // the browser's own text undo
assert.equal(K('z', {metaKey: true, targetTag: 'INPUT', targetType: 'text'}), null);
assert.equal(K('z'), null);                                            // a bare z is nothing
// undo stack
let u = [];
const before0 = s.cards.b;                                             // undefined: never rated
s = rs.rsApply(s, {type: 'rate', id: 'b', verdict: 'cant_tell', adjust: {shadows: 3}});
u = rs.rsUndoPush(u, 'b', before0, s.cards.b);
assert.deepEqual(u, [{id: 'b', prev: null}]);
const before1 = s.cards.b;
s = rs.rsApply(s, {type: 'rate', id: 'b', verdict: 'level'});
u = rs.rsUndoPush(u, 'b', before1, s.cards.b);
assert.deepEqual(u[1], {id: 'b', prev: {verdict: 'cant_tell', adjust: {shadows: 3}}});
assert.equal(rs.rsUndoPush(u, 'b', s.cards.b, s.cards.b), u);          // no change, nothing recorded
s = rs.rsApply(s, {type: 'note', id: 'b', text: 'kept'});
u = rs.rsUndoLoad(JSON.stringify(u));                                 // round trip through storage
let r = rs.rsUndoPop(u);
s = rs.rsApply(s, rs.rsUndoAction(r.entry));
assert.deepEqual(s.cards.b, {verdict: 'cant_tell', note: 'kept', looked_around: false, adjust: {shadows: 3}});
r = rs.rsUndoPop(r.stack);
s = rs.rsApply(s, rs.rsUndoAction(r.entry));
assert.equal(s.cards.b.verdict, null);
assert.equal(s.cards.b.adjust, undefined);
assert.equal(s.cards.b.note, 'kept');
assert.deepEqual(rs.rsUndoPop(r.stack), {stack: [], entry: null});
// verdict_was comes back with the verdict it described
const aliased = {verdict: 'fine', verdict_was: 'level'};
const e = rs.rsUndoPush([], 'c', aliased, {verdict: 'bad'})[0];
assert.deepEqual(rs.rsApply(rs.rsEmptyState(), rs.rsUndoAction(e)).cards.c,
                 {verdict: 'fine', verdict_was: 'level', note: '', looked_around: false});
// a restore supersedes a queued rate for the same card, and replays idempotently
const q = rs.rsQueue([{type: 'rate', id: 'b', verdict: 'level', adjust: null}], {type: 'restore', id: 'b', prev: null});
assert.deepEqual(q, [{type: 'restore', id: 'b', prev: null}]);
// limit, unreadable stacks
let big = [];
for (let i = 0; i < 505; i++) big = rs.rsUndoPush(big, 'x' + i, undefined, {verdict: 'level'});
assert.equal(big.length, 500);
assert.equal(big[0].id, 'x5');
for (const raw of [null, '', 'nope', '{}', '[1, {"id": 2}]']) assert.deepEqual(rs.rsUndoLoad(raw), [], raw);
// the undo key is not under the state prefix: no orphan, and the state key is unchanged
assert.equal(rs.rsStateKey('sh', 'abc'), 'reviewsheet:sh:abc');
const st = fakeStorage({'reviewsheet:sh:abc': '{"cards":{}}', [rs.rsUndoKey('sh', 'abc')]: '[]'});
assert.deepEqual(rs.rsOrphans(st, 'sh', 'reviewsheet:sh:abc'), []);
''')


def test_page_has_the_undo_button():
    """The Undo button is in the bar, starts disabled and names its shortcut."""
    html_text = (ASSETS / 'review_sheet_page.html').read_text(encoding='utf-8')
    m = re.search(r'<button[^>]*id="rs-undo"[^>]*>', html_text)
    assert m and 'aria-keyshortcuts="Control+Z"' in m.group(0) and 'disabled' in m.group(0)
