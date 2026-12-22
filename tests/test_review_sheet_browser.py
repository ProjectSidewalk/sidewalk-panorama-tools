"""The review sheet's wiring, driven in headless Chrome (#278 review 1 S2).

The other review-sheet tests run the page's pure functions under node; `rsMount`, which wires them to the DOM, has
no stub there. This test builds a real page, seeds its storage, drives it with key presses and clicks, and reads
what the page stored and exported. It checks the wiring that the pure-function tests cannot reach:

* timing carries from an earlier build with the same bind even when this page's verdict key already exists;
* a rating writes the verdict key before the timing key;
* the current card is tracked on focus in the grid and on a card step inside the zoom view;
* the 15 s tick saves timing with no other event;
* Back to last rated is enabled once a card is rated, shows the card it reaches, and hides it again on moving on;
* the lockout cue marks every verdict button while a press is dropped, and clears;
* the clock stops past the idle limit and an input starts it again; Back in the zoom view stays in the zoom view;
* the export carries `timing` and the version-2 fields.

Chrome runs with virtual time (``--virtual-time-budget``), so the page's timers run in about a second of real time.
Without Chrome the test skips locally and fails under CI: the GitHub ubuntu-24.04 image ships Google Chrome, so
nothing is installed for it. Set REVIEW_SHEET_CHROME to use another binary.
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

from sidewalk_panorama_tools import review_sheet as rs

SHEET = 'browser_check'
BIND = 'rater=rater1'
CARDS = ['a', 'b', 'c', 'd', 'e']
EARLIER = 'reviewsheet-time:%s:00000000000000ee' % SHEET     # an earlier build's timing key, same sheet and bind
CARRIED_START = '2026-01-01T00:00:00.000Z'

DRIVER = r'''
<pre id="rs-test-result">PENDING</pre>
<script>
(async () => {
  const out = {};
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const $ = (id) => document.getElementById(id);
  const key = (k) => (document.activeElement || document.body).dispatchEvent(
    new KeyboardEvent('keydown', {key: k, bubbles: true, cancelable: true}));
  const vis = () => [...document.querySelectorAll('.rs-card')].filter((c) => !c.hidden).map((c) => c.dataset.id);
  const time = () => JSON.parse(localStorage.getItem(window.RS_TEST.timeKey));
  try {
    out.boot = time();
    out.backDisabledAtStart = $('rs-back').disabled;
    if (!$('rs-hide').checked) $('rs-hide').click();
    $('open-a').focus();
    await sleep(600);                                       // past the input lockout
    out.afterFocus = time();
    window.RS_TEST.writes.length = 0;
    // the class and aria-disabled counted apart, so a page that clears one and not the other fails (review 2)
    const locked = () => {
      const bs = [...document.querySelectorAll('button[data-verdict]')];
      return {cls: bs.filter((b) => b.classList.contains('rs-locked')).length,
              aria: bs.filter((b) => b.getAttribute('aria-disabled') === 'true').length};
    };
    out.lockedBefore = locked();
    key('1');                                               // rates a, moves to b
    out.rateWrites = window.RS_TEST.writes.slice();
    out.lockedAfterRating = locked();
    out.buttons = document.querySelectorAll('button[data-verdict]').length;
    key('2');                                               // inside the lockout: dropped
    out.verdictsInLockout = JSON.parse(localStorage.getItem(window.RS_TEST.verdictKey));
    await sleep(600);
    out.lockedAfterLockout = locked();
    key('2');                                               // rates b, moves to c
    await sleep(600);
    out.backDisabledAfterRating = $('rs-back').disabled;
    out.visAfterRating = vis();
    key('b');
    out.visOnBack = vis();
    out.focusOnBack = document.activeElement && document.activeElement.closest('.rs-card')
      ? document.activeElement.closest('.rs-card').dataset.id : null;
    $('open-d').focus();                                    // moving on by focus alone (Tab, a click): no hide pass
    await sleep(600);
    out.visAfterFocusMove = vis();
    key('b');
    out.visOnBackAgain = vis();
    key('n');                                               // on to the next undecided card
    await sleep(600);
    out.visAfterNext = vis();
    // the zoom view: open c, then step to d with the arrow key (focus stays in the dialog)
    out.beforeZoom = time();
    $('open-c').click();
    await sleep(600);
    out.zoomOpen = $('rs-zoom').open;
    key('ArrowRight');
    await sleep(600);
    out.afterStep = time();
    key('b');                                               // Back inside the zoom view: opens the card there
    await sleep(600);
    out.zoomOpenOnBack = $('rs-zoom').open;
    out.zoomTitleOnBack = $('rs-zoom-title').textContent;
    key('Escape');
    await sleep(100);
    // the tick: an input, then 31 s with no other event (two ticks; idle is 60 s)
    key('Shift');
    out.beforeTick = time();
    await sleep(31000);
    out.afterTick = time();
    // the input listeners: idle past the 60 s limit and the count stops; a key starts it again (review 2)
    await sleep(70000);
    out.idleA = time();
    await sleep(20000);
    out.idleB = time();
    key('Shift');
    await sleep(31000);
    out.afterInput = time();
    // the export, caught before any download: no blob URL is made and the link is never followed
    let blob = null;
    URL.createObjectURL = (b) => { blob = b; return 'blob:rs-test'; };
    URL.revokeObjectURL = () => {};
    HTMLAnchorElement.prototype.click = function () { out.downloadName = this.download; };
    $('rs-export').click();
    await sleep(50);
    out.export = blob ? JSON.parse(await blob.text()) : null;
  } catch (e) {
    out.error = String(e && e.stack || e);
  }
  $('rs-test-result').textContent = 'RESULT' + JSON.stringify(out) + 'END';
})();
</script>
'''


def _chrome():
    """The Chrome binary, or None."""
    env = os.environ.get('REVIEW_SHEET_CHROME')
    if env:
        return env
    for name in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'chrome'):
        found = shutil.which(name)
        if found:
            return found
    mac = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
    return mac if os.path.exists(mac) else None


def _page():
    """A five-card page, its storage seeded before rsMount runs, with the driver appended."""
    page = rs.build_card_sheet(sheet=SHEET, title='Browser check', intro_html='<p>Rubric</p>', question='Is it level?',
                               verdicts=[('yes', 'Yes'), ('no', 'No'), ('cant_tell', "Can't tell")], bind=BIND,
                               cards=[{'id': c, 'label': 'Card ' + c, 'img': 'img/%s.png' % c, 'alt': 'photo ' + c}
                                      for c in CARDS])
    items = rs.items_sha(CARDS, BIND)
    earlier = {'bind_sha': rs.bind_sha(BIND),
               'cards': {'a': {'first_shown_at': CARRIED_START, 'first_rated_at': None, 'active_ms': 50000, 'views': 1}},
               'sittings': [{'start': CARRIED_START, 'end': '2026-01-01T00:01:00.000Z', 'active_ms': 50000}]}
    # Before rsMount: an earlier build's timing, and this page's verdict key already present (so the verdict
    # carry-over does not run, and timing must carry anyway); every storage write is logged in order.
    seed = f'''<script>
localStorage.clear();
localStorage.setItem({json.dumps(EARLIER)}, {json.dumps(json.dumps(earlier))});
localStorage.setItem({json.dumps('reviewsheet:%s:%s' % (SHEET, items))}, JSON.stringify(rsEmptyState()));
window.RS_TEST = {{timeKey: {json.dumps('reviewsheet-time:%s:%s' % (SHEET, items))},
                  verdictKey: {json.dumps('reviewsheet:%s:%s' % (SHEET, items))}, writes: []}};
const rsTestSet = Storage.prototype.setItem;
Storage.prototype.setItem = function (k, v) {{ window.RS_TEST.writes.push(k); return rsTestSet.call(this, k, v); }};
</script>
<script>
rsMount('''
    assert page.count('<script>\nrsMount(') == 1
    return page.replace('<script>\nrsMount(', seed, 1).replace('</body>', DRIVER + '</body>', 1)


@pytest.fixture(scope='module')
def run(tmp_path_factory):
    chrome = _chrome()
    if chrome is None:
        if os.environ.get('CI'):
            pytest.fail('Chrome is required under CI for the review-sheet browser test')
        pytest.skip('Chrome not installed')
    d = tmp_path_factory.mktemp('browser')
    page = d / 'page.html'
    page.write_text(_page(), encoding='utf-8')
    # Reduced motion and a window taller than the page: nothing scrolls, smoothly or late, so no stray scroll event
    # (an input to the timing clock) lands in the idle window.
    args = [chrome, '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
            '--force-prefers-reduced-motion', '--window-size=1280,8000',
            '--user-data-dir=' + str(d / 'profile'), '--virtual-time-budget=240000', '--dump-dom', page.as_uri()]
    if sys.platform.startswith('linux') and os.environ.get('CI'):
        args.insert(1, '--no-sandbox')    # unprivileged user namespaces are restricted on ubuntu-24.04 runners
    # A zone with no daylight saving and a positive offset, so the export's tz_offset_min sign is checked in CI too.
    env = dict(os.environ, TZ='Asia/Kolkata')
    r = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', timeout=180, env=env)
    m = re.search(r'<pre id="rs-test-result">RESULT(.*?)END</pre>', r.stdout, re.S)
    assert m, (r.returncode, r.stdout[-2000:], r.stderr[-2000:])
    out = json.loads(html.unescape(m.group(1)))
    assert 'error' not in out, out['error']
    return out


def test_timing_carries_even_when_the_verdict_key_exists(run):
    """The earlier build's timing is merged in at boot, sitting marked carried, although this page's verdict key
    was already there (verdict carry-over did not run)."""
    boot = run['boot']
    assert boot is not None, 'nothing was written to the timing key at boot'
    assert boot['sittings'][0]['start'] == CARRIED_START and boot['sittings'][0]['carried'] is True
    assert boot['cards']['a']['active_ms'] == 50000


def test_focus_in_the_grid_makes_a_card_current(run):
    """Focusing card a's button makes it the current card: its views go up from the carried 1."""
    assert run['afterFocus']['cards']['a']['views'] == 2
    assert run['afterFocus']['cards']['a']['first_shown_at'] == CARRIED_START


def test_a_rating_writes_the_verdict_before_the_timing(run):
    """The verdict key is written before the timing key on a rating."""
    writes = run['rateWrites']
    verdict = 'reviewsheet:%s:%s' % (SHEET, rs.items_sha(CARDS, BIND))
    assert verdict in writes and 'reviewsheet-time:' + verdict.split(':', 1)[1] in writes, writes
    assert writes.index(verdict) < writes.index('reviewsheet-time:' + verdict.split(':', 1)[1]), writes


def test_back_is_enabled_shows_the_card_and_hides_it_again(run):
    """Back is disabled before any rating and enabled after; with Hide decided on it shows the card rated last
    (b) among the decided ones and focuses it, and moving on (focus moved to another card, or Next) hides it again."""
    assert run['backDisabledAtStart'] is True and run['backDisabledAfterRating'] is False
    assert run['visAfterRating'] == ['c', 'd', 'e']
    assert run['visOnBack'] == ['b', 'c', 'd', 'e'] and run['focusOnBack'] == 'b'
    assert run['visAfterFocusMove'] == ['c', 'd', 'e']
    assert run['visOnBackAgain'] == ['b', 'c', 'd', 'e']
    assert run['visAfterNext'] == ['c', 'd', 'e']


def test_a_card_step_in_the_zoom_view_makes_the_new_card_current(run):
    """In the zoom view, ArrowRight steps from c to d with focus kept in the dialog; d becomes current."""
    assert run['zoomOpen'] is True
    views = lambda t: t['cards'].get('d', {}).get('views', 0)     # noqa: E731
    assert views(run['afterStep']) == views(run['beforeZoom']) + 1


def test_the_lockout_cue_marks_every_verdict_button_then_clears(run):
    """Moving to the next card starts the input lockout: every verdict button has the class and aria-disabled, a
    press inside it is dropped (b stays undecided), and after it no button is marked."""
    none, every = {'cls': 0, 'aria': 0}, {'cls': 18, 'aria': 18}
    assert run['buttons'] == 18                                      # five cards and the zoom view, three answers each
    assert run['lockedBefore'] == none and run['lockedAfterRating'] == every and run['lockedAfterLockout'] == none
    assert set(run['verdictsInLockout']['cards']) == {'a'}


def test_back_in_the_zoom_view_opens_the_card_there(run):
    """Back pressed in the zoom view (on d, undecided) opens the card rated last (b) in the zoom view, not in the
    grid behind it."""
    assert run['zoomOpenOnBack'] is True and 'Card b' in run['zoomTitleOnBack']


def test_the_input_listeners_restart_the_clock_after_idle(run):
    """Past the 60 s idle limit the stored active time stops growing; one key press starts it again (the
    capture-phase input listeners), and the next tick saves at least 15 s more."""
    total = lambda t: sum(s['active_ms'] for s in t['sittings'] if not s.get('carried'))   # noqa: E731
    assert total(run['idleB']) == total(run['idleA'])
    assert total(run['afterInput']) >= total(run['idleB']) + 15000


def test_the_tick_saves_timing_with_no_other_event(run):
    """After an input and 31 s with no other event, the stored active time has grown by at least 15 s: two
    ticks fall in that window, the later one at least 15 s into it, and each saves."""
    total = lambda t: sum(s['active_ms'] for s in t['sittings'] if not s.get('carried'))   # noqa: E731
    assert total(run['afterTick']) >= total(run['beforeTick']) + 15000


def test_the_export_carries_timing_and_the_version_2_fields(run):
    """The Export button's file has timing and every version-2 field, in the documented order."""
    e = run['export']
    assert list(e)[7:] == ['timing', 'export_version', 'rubric', 'bind_sha256_16', 'n_items', 'builder']
    assert e['export_version'] == 2 and e['n_items'] == 5 and e['bind_sha256_16'] == rs.bind_sha(BIND)
    assert e['timing']['sittings'][0]['carried'] is True
    assert e['verdicts'] == {'a': 'yes', 'b': 'no'}
    # rate() records each card's first verdict time in the timing, equal to the verdict's own (review 2)
    assert e['timing']['cards_rated'] == 2
    for c in ('a', 'b'):
        assert e['timing']['cards'][c]['first_rated_at'] == e['cards'][c]['rated_at']
    assert e['timing']['tz_offset_min'] == 330                    # the page ran with TZ=Asia/Kolkata (UTC+5:30)
    assert run['downloadName'].endswith('.json')
