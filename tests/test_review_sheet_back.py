"""Back to last rated, no 9-answer cap, and a cue during the input lockout (#276, commit 4).

Back to last rated (button and key `b`) moves to the decided card with the newest rated_at older than the current
card's, unhiding it while it is current; it changes no state and never touches the undo stack. Digits 1-9 rate
with the first nine answers; a sheet may have more, reached by click or Tab. While the verdict-input lockout is on,
the verdict buttons say so (a class and aria-disabled), so a dropped click is no longer silent.
"""
import re

from sidewalk_panorama_tools import review_sheet as rs
from test_review_sheet import MODULE_JS, run_node, sheet

STATE = r'''
const at = (s) => `2026-12-21T10:00:0${s}.000Z`;
const order = ['a', 'b', 'c', 'd', 'e', 'f'];
let s = rs.rsEmptyState();
s = rs.rsApply(s, {type: 'rate', id: 'c', verdict: 'level', at: at(1)});
s = rs.rsApply(s, {type: 'rate', id: 'a', verdict: 'level', at: at(2)});
s = rs.rsApply(s, {type: 'rate', id: 'e', verdict: 'cant_tell', at: at(3)});
s = rs.rsApply(s, {type: 'rate', id: 'b', verdict: 'level', at: at(4)});
s = rs.rsApply(s, {type: 'clear', id: 'b', at: at(5)});                       // cleared: does not count
s.cards.d = {verdict: 'level', note: '', looked_around: false, carried: true, rated_at: at(9)};  // carried, never confirmed: newest, still skipped
s.cards.f = {verdict: 'level', note: '', looked_around: false};               // decided, no time (an old save)
'''


def _mount():
    js = MODULE_JS.read_text(encoding='utf-8')
    return js[js.index('function rsMount('):]


def test_back_steps_by_rated_at_and_skips_cleared(tmp_path):
    """From an undecided card: the newest rated; then each press steps to the next older one, by rated_at, not
    page order; cleared, carried-unconfirmed and untimed cards are skipped; a confirmed carried card counts.
    Kills: page order instead of rated_at, a cleared card counted, no further step from the card back reached."""
    run_node(tmp_path, STATE + r'''
assert.equal(rs.rsBack(s, order, null), 'e');
assert.equal(rs.rsBack(s, order, 'f'), 'e');                                    // f has no rated_at: newest overall
assert.equal(rs.rsBack(s, order, 'e'), 'a');
assert.equal(rs.rsBack(s, order, 'a'), 'c');
assert.equal(rs.rsBack(s, order, 'c'), null);                                  // nothing older
const s2 = rs.rsApply(s, {type: 'rate', id: 'd', verdict: 'level', at: at(6)});  // confirmed: now it counts
assert.equal(rs.rsBack(s2, order, null), 'd');
assert.equal(rs.rsBack(s2, order, 'd'), 'e');
// two cards rated in the same millisecond: page order breaks the tie, so each press still moves
let t = rs.rsApply(rs.rsEmptyState(), {type: 'rate', id: 'x', verdict: 'level', at: at(1)});
t = rs.rsApply(t, {type: 'rate', id: 'y', verdict: 'level', at: at(1)});
assert.equal(rs.rsBack(t, ['x', 'y'], null), 'y');
assert.equal(rs.rsBack(t, ['x', 'y'], 'y'), 'x');
assert.equal(rs.rsBack(t, ['x', 'y'], 'x'), null);
assert.equal(rs.rsBack(rs.rsEmptyState(), order, null), null);
// the key: b (or B), shortcuts on, not in a text field, with or without a current card
const ctx = {shortcuts: true, zoomOpen: false, current: null, verdicts: CFG.verdicts};
assert.deepEqual(rs.rsKeyAction({key: 'b', targetTag: 'DIV'}, ctx), {type: 'back'});
assert.deepEqual(rs.rsKeyAction({key: 'B', targetTag: 'DIV'}, ctx), {type: 'back'});
assert.equal(rs.rsKeyAction({key: 'b', targetTag: 'TEXTAREA'}, ctx), null);
assert.equal(rs.rsKeyAction({key: 'b', targetTag: 'DIV'}, Object.assign({}, ctx, {shortcuts: false})), null);
assert.equal(rs.rsKeyAction({key: 'b', targetTag: 'DIV', repeat: true}, ctx), null);
assert.equal(rs.rsKeyAction({key: 'b', targetTag: 'DIV', ctrlKey: true}, ctx), null);
''')


def test_back_unhides_then_rehides(tmp_path):
    """With Hide decided on, the card Back reaches is shown (every other decided card stays hidden); the next
    Back, or a move on, hides it again (the hide pass). With Hide decided off nothing is hidden."""
    run_node(tmp_path, STATE + r'''
const shown = rs.rsBackHidden(s, order, true, 'e');
assert.deepEqual(shown, ['a', 'c', 'd', 'f']);                                 // e shown, the rest still hidden
const further = rs.rsBackHidden(s, order, true, rs.rsBack(s, order, 'e'));
assert.deepEqual(further, ['c', 'd', 'e', 'f']);                               // e hidden again, a shown
assert.deepEqual(rs.rsHidePass(s, order, true), ['a', 'c', 'd', 'e', 'f']);    // moving on: all decided hidden
assert.deepEqual(rs.rsBackHidden(s, order, false, 'e'), []);
''')
    mount = _mount()
    back = mount[mount.index('function doBack('):]
    back = back[:back.index('\n  }\n')]
    assert 'hidePass(id)' in back and 'rsBackHidden(' in mount
    # moving on to another card hides the one Back showed (leaveHeld), in the grid and in the zoom view
    assert mount.count('leaveHeld(') >= 3


def test_back_leaves_the_undo_stack_alone():
    """Back changes no state and is never undoable: doBack commits nothing and records nothing, and Undo still
    reverts the last verdict change wherever the rater is."""
    mount = _mount()
    back = mount[mount.index('function doBack('):]
    back = back[:back.index('\n  }\n')]
    for call in ('commit(', 'recordUndo(', 'rsUndoPush(', 'saveUndo(', 'setItem('):
        assert call not in back, call
    assert "$('rs-back').addEventListener('click', doBack)" in mount
    assert re.search(r"a\.type === 'back'\) doBack\(\)", mount)
    page = sheet()
    btn = re.search(r'<button[^>]*id="rs-back"[^>]*>(.*?)</button>', page)
    assert btn and 'aria-keyshortcuts="B"' in btn.group(0) and 'Back to last rated' in btn.group(1)
    assert page.index('id="rs-undo"') < page.index('id="rs-back"')                 # beside Undo
    assert '<kbd>b</kbd>' in page.split('class="rs-keys-help"')[1].split('</p>')[0]   # in the keys help


def test_more_than_nine_verdicts_build_and_keys_stop_at_nine(tmp_path):
    """Eleven answers build; the first nine carry their digit and are in the keys help, the last two are
    buttons without a key; digits still stop at nine. Fewer than two is still refused."""
    vs = [(f'v{i}', f'answer {i}') for i in range(1, 12)]
    page = sheet(verdicts=vs)
    for i in range(1, 12):
        btn = re.search(r'<button type="button" data-verdict="v%d" data-id="p:1.x"[^>]*>(.*?)</button>' % i, page)
        assert btn, i
        assert ('<span class="rs-key" aria-hidden="true">%d</span>' % i in btn.group(1)) == (i <= 9), i
    help_text = page.split('class="rs-keys-help"')[1].split('</p>')[0]
    assert '<kbd>9</kbd> answer 9' in help_text and '<kbd>10</kbd>' not in help_text and 'answer 10' not in help_text
    assert not hasattr(rs, 'MAX_VERDICTS')
    run_node(tmp_path, r'''
const vs = Array.from({length: 11}, (_, i) => [`v${i + 1}`, `answer ${i + 1}`]);
const ctx = {shortcuts: true, zoomOpen: false, current: 'c1', verdicts: vs};
assert.equal(rs.rsKeyAction({key: '9', targetTag: 'DIV'}, ctx).verdict, 'v9');
assert.equal(rs.rsKeyAction({key: '1', targetTag: 'DIV'}, ctx).verdict, 'v1');
''')
    try:
        sheet(verdicts=vs[:1])
    except ValueError:
        pass
    else:
        raise AssertionError('one verdict was accepted')


def test_lock_view_marks_buttons_only_while_locked(tmp_path):
    """rsLockView says locked (and for how long) only inside the lockout; the page marks every verdict button
    with a class and aria-disabled for exactly that long, with no announcement; the cue is not colour alone
    (a dashed border) and has no motion under prefers-reduced-motion."""
    run_node(tmp_path, r'''
assert.deepEqual(rs.rsLockView(1000, 1400), {locked: true, remainingMs: 400});
assert.deepEqual(rs.rsLockView(1400, 1400), {locked: false, remainingMs: 0});
assert.deepEqual(rs.rsLockView(5, -Infinity), {locked: false, remainingMs: 0});
''')
    mount = _mount()
    paint = mount[mount.index('function paintLock('):]
    paint = paint[:paint.index('\n  }\n')]
    assert "classList.toggle('rs-locked'" in paint and "setAttribute('aria-disabled', 'true')" in paint
    assert "removeAttribute('aria-disabled')" in paint and 'announce(' not in paint
    lock = mount[mount.index('function lockInput('):]
    assert 'paintLock()' in lock[:lock.index('\n  }\n')]
    css = rs._asset('review_sheet_page.html')
    rule = re.search(r'button\[data-verdict\]\.rs-locked \{([^}]*)\}', css)
    assert rule and 'border-style: dashed' in rule.group(1)
    assert '@media (prefers-reduced-motion: reduce) { * { scroll-behavior: auto !important; transition: none !important; } }' in css
