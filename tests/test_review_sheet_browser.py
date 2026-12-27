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
* the export carries `timing` and the version-2 fields;
* a card another tab decides hides here, but not the card the rater is on, which hides once they move on;
* a key pressed straight after the zoom view closes acts on the card the view ended on, never the one that opened it;
* a photo's number, on a card with several photos, is not drawn over the photo.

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
import warnings

import pytest

from sidewalk_panorama_tools import review_sheet as rs

SHEET = 'browser_check'
BIND = 'rater=rater1'
CARDS = ['a', 'b', 'c', 'd', 'e']
CHROME_TIMEOUT_S = 60      # a run takes about 2 s
EARLIER = 'reviewsheet-time:%s:00000000000000ee' % SHEET     # an earlier build's timing key, same sheet and bind
CARRIED_START = '2026-01-01T00:00:00.000Z'

# A driver is HEAD + its steps + TAIL: the steps fill `out`, which the page prints for the test to read.
HEAD = r'''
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
'''

TAIL = r'''  } catch (e) {
    out.error = String(e && e.stack || e);
  }
  $('rs-test-result').textContent = 'RESULT' + JSON.stringify(out) + 'END';
})();
</script>
'''

DRIVER = HEAD + r'''    out.boot = time();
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
''' + TAIL

# A second tab's verdicts, in a Chrome run of their own: after the first driver's Esc (its close event can come late
# under virtual time) or its export (an asynchronous read, during which the virtual clock runs on), these steps flake.
OTHER_TAB = HEAD + r'''    if (!$('rs-hide').checked) $('rs-hide').click();
    $('open-a').focus();
    await sleep(600);
    key('1');                                               // rates a, moves to b
    await sleep(600);
    key('2');                                               // rates b, moves to c
    await sleep(600);
    // another tab changes a card: what that tab stored, and the storage event the browser sends this one
    const other = (id, verdict) => {
      const k = window.RS_TEST.verdictKey;
      const s = JSON.parse(localStorage.getItem(k));
      s.cards[id] = Object.assign({}, s.cards[id], {verdict, rated_at: verdict ? new Date().toISOString() : null});
      const v = JSON.stringify(s);
      localStorage.setItem(k, v);
      window.dispatchEvent(new StorageEvent('storage', {key: k, newValue: v}));
    };
    const at = () => {
      const c = document.activeElement && document.activeElement.closest('.rs-card');
      return {vis: vis(), focus: c ? c.dataset.id : null};
    };
    $('open-c').focus();
    await sleep(600);
    other('c', 'yes');                                      // the focused card
    out.otherRatesFocused = at();
    await sleep(0);
    out.saidOnFocused = $('rs-live').textContent;
    other('d', 'no');                                       // another card: hides, and nothing is said
    await sleep(0);
    out.saidOnOther = $('rs-live').textContent;
    other('d', null);
    other('c', null);
    await sleep(0);
    out.saidOnCleared = $('rs-live').textContent;
    other('c', 'yes');
    out.otherVerdictShown = document.querySelectorAll('#card-c button[data-verdict="yes"][aria-pressed="true"]').length;
    key('b');                                               // Back to b, then focus goes to the bar
    $('rs-next').focus();
    other('d', 'yes');                                      // b stays (Back holds it), d hides
    out.otherRatesWhileBack = at();
    $('open-e').focus();                                    // moving on: b hides
    out.otherMovedOn = at();
    $('rs-next').focus();
    other('e', 'yes');                                      // e is highlighted but has no focus: hides
    out.otherRatesUnfocused = at();
    other('e', null);
    other('d', null);
    const zoomed = () => ({vis: vis(), open: $('rs-zoom').open, title: $('rs-zoom-title').textContent});
    $('open-d').click();
    await sleep(600);
    other('d', 'yes');                                      // the card open in the zoom view
    out.otherRatesZoomed = zoomed();
    await sleep(0);
    out.saidInZoom = $('rs-zoom-live').textContent;
    key('ArrowRight');                                      // moving on inside the zoom view: d hides
    await sleep(600);
    out.otherZoomStepped = zoomed();
    key('1');                                               // rates e, the last one: the view stays, its card hides
    await sleep(600);
    out.lastRatedZoomed = zoomed();
    other('a', 'no');                                       // any save from the other tab: e stays hidden
    out.otherSavesAfterLast = zoomed();
''' + TAIL

# Keys pressed straight after the zoom view closes. dialog.close() puts focus on the button that opened the view at
# once, and the browser's close event comes in a later task: a close and a key in one task fall between the two. Under
# virtual time that event can be seconds late, so the driver sends one itself after the key (lateEvent).
ZOOM_HELP = HEAD + r'''    const T = window.RS_TEST;
    const store = (v) => {                                  // another tab's write replaces this page's verdicts
      localStorage.setItem(T.verdictKey, JSON.stringify(v));
      window.dispatchEvent(new StorageEvent('storage', {key: T.verdictKey, newValue: JSON.stringify(v)}));
    };
    const views = () => {
      window.dispatchEvent(new Event('pagehide'));          // saves the timing now
      return Object.fromEntries(Object.entries(time().cards).map(([id, c]) => [id, c.views]));
    };
    const grew = (from, to) => Object.fromEntries(
      Object.keys(to).filter((id) => to[id] !== (from[id] || 0)).map((id) => [id, to[id] - (from[id] || 0)]));
    const at = () => {
      const s = JSON.parse(localStorage.getItem(T.verdictKey)).cards;
      const ae = document.activeElement;
      const c = ae && ae.closest('.rs-card');
      return {verdicts: Object.fromEntries(Object.keys(s).filter((id) => s[id].verdict).map((id) => [id, s[id].verdict])),
              focus: $('rs-zoom').open ? 'zoom' : c ? c.dataset.id : ae && ae.id,
              title: $('rs-zoom').open ? $('rs-zoom-title').textContent : null};
    };
    // A key as the browser handles it: Enter also clicks the focused button, unless the page took the key.
    const press = (k, more) => {
      const ae = document.activeElement || document.body;
      const go = ae.dispatchEvent(new KeyboardEvent('keydown', Object.assign({key: k, bubbles: true, cancelable: true}, more)));
      if (k === 'Enter' && go && document.activeElement.tagName === 'BUTTON') document.activeElement.click();
    };
    const lateEvent = () => $('rs-zoom').dispatchEvent(new Event('close'));
'''
ZOOM_CLOSE = ZOOM_HELP + r'''    const CLOSE = {esc: () => press('Escape'), button: () => $('rs-zoom-close').click(),
                   browser: () => $('rs-zoom').close()};    // a close the page did not make: only the event tells it
    const KEYS = {digit: () => press('3'), clear: () => press('0'), enter: () => press('Enter'),
                  undo: () => press('z', {ctrlKey: true}), back: () => press('b'), none: () => {}};
    // a and b rated in the zoom view opened from a, which is then on c
    const rateTwo = async () => {
      store(rsEmptyState());
      $('open-a').focus();
      $('open-a').click();
      await sleep(600);
      press('1');
      await sleep(600);
      press('2');
      await sleep(600);
    };
    out.after = {};
    for (const how of Object.keys(CLOSE)) {
      for (const k of Object.keys(KEYS)) {
        await rateTwo();
        if (k === 'clear') {                                // 0 on a decided card: step back to b
          press('ArrowLeft');
          await sleep(600);
        }
        const v = views();
        CLOSE[how]();
        const closed = at();                                // focus the moment the view has shut
        KEYS[k]();
        lateEvent();
        await sleep(600);
        const settled = at();
        const grown = grew(v, views());
        let next = null;
        if (k === 'enter' || k === 'undo' || k === 'back') { // where the key left the rater, a digit works
          press('3');
          await sleep(600);
          next = at().verdicts;
        }
        out.after[how + ' ' + k] = {closed, settled, grown, next};
        if ($('rs-zoom').open) press('Escape');
        await sleep(600);
      }
    }
    // Hide decided on: Back in the zoom view shows b again (decided), and closing on it keeps it shown and focused
    store(rsEmptyState());
    $('open-d').focus();
    await sleep(600);
    press('1');
    await sleep(600);
    $('rs-hide').click();
    $('open-a').focus();
    $('open-a').click();
    await sleep(600);
    press('b');
    await sleep(600);
    out.heldTitle = $('rs-zoom-title').textContent;
    press('Escape');
    await sleep(600);
    out.held = Object.assign(at(), {vis: vis()});
    $('rs-hide').click();
    // The last card decided in the zoom view: closing goes to Export, and a digit then rates nothing
    await rateTwo();
    for (const k of ['1', '1', '1']) {
      press(k);
      await sleep(600);
    }
    const all = at().verdicts;
    press('Escape');
    press('3');
    lateEvent();
    await sleep(600);
    out.lastCard = {before: all, after: at()};
    // ... but not when the view was reopened on another card before the browser's close event
    $('open-e').focus();
    $('open-e').click();
    await sleep(600);
    press('1');                                             // every card is decided: closing goes to Export
    await sleep(600);
    $('rs-zoom').close();
    $('open-a').click();
    lateEvent();
    await sleep(600);
    out.reopened = at();
    press('Escape');
    await sleep(600);
    out.reopenedClosed = at();
''' + TAIL

# What each close step is for (review 1 of #281, N2, N3, N4 and Gemini 4 Neon's finding 3), on cards with a look-around
# (a, b, c), one photo (v) and two (w), with a stand-in for Pannellum whose events the driver sends.
CLOSE_STEPS = ZOOM_HELP + r'''    const made = [];
    let destroyed = 0;
    window.pannellum = {viewer: () => {
      const h = {};
      made.push(h);
      return {on: (e, f) => { h[e] = f; }, destroy() { destroyed += 1; }, getPitch: () => 0, setPitch() {}};
    }};
    const panos = () => { window.PANO = {a: 'data:,a', b: 'data:,b', c: 'data:,c', v: 'data:,v'}; };
    // the zoom image's own load and error events are stopped, so the driver decides when it loads
    let real = true;
    for (const type of ['load', 'error']) {
      document.addEventListener(type, (e) => { if (real && e.target === $('rs-zoom-img')) e.stopImmediatePropagation(); }, true);
    }
    const open = async (id) => {
      panos();
      $('open-' + id).focus();
      $('open-' + id).click();
      await sleep(600);
    };
    store(rsEmptyState());

    // gen: a look-around that finishes loading after the view has shut changes nothing
    await open('a');
    out.viewers = made.length;
    press('Escape');
    out.destroyed = destroyed;
    made[0].load();
    out.lateLook = {photoHidden: $('rs-zoom-img').hidden, status: $('rs-zoom-status').textContent};
    // Enter, Esc, Enter in one burst: the look-around of the reopened view loads
    panos();
    press('Enter');
    press('Escape');
    panos();
    press('Enter');
    lateEvent();
    await sleep(600);
    made[made.length - 1].load();
    out.burst = Object.assign(at(), {status: $('rs-zoom-status').textContent});
    press('Escape');
    await sleep(600);

    // lockOnLoad: the zoom image loading after the view has shut does not lock the grid
    await open('b');
    const locked = () => document.querySelectorAll('button[data-verdict].rs-locked').length;
    real = false;
    $('rs-zoom-img').dispatchEvent(new Event('load'));
    out.lockOnImage = locked();                             // while the view is open it does (the control)
    real = true;
    press('Escape');
    await sleep(600);
    await open('b');
    press('Escape');
    out.lockBefore = locked();
    real = false;
    $('rs-zoom-img').dispatchEvent(new Event('load'));
    out.lockAfter = locked();
    real = true;

    // ... nor between a close the browser made and its event, and the close steps still run
    await sleep(600);
    await open('b');
    $('rs-card-next').click();
    await sleep(600);
    $('rs-zoom').close();
    real = false;
    $('rs-zoom-img').dispatchEvent(new Event('load'));
    lateEvent();
    out.lockInGap = {locked: locked(), focus: at().focus};
    real = true;

    // a held Enter on Close, or on a card's photo, opens nothing; nor after a close the browser made
    await open('c');
    $('rs-zoom-close').focus();
    press('Enter');
    press('Enter', {repeat: true});
    out.heldOnClose = at();
    out.heldSpaceTaken = !document.activeElement.dispatchEvent(
      new KeyboardEvent('keydown', {key: ' ', repeat: true, bubbles: true, cancelable: true}));
    $('open-w~2').focus();
    press('Enter', {repeat: true});
    out.heldOnPhoto = at();
    await open('c');
    $('rs-zoom').close();
    press('Enter', {repeat: true});
    lateEvent();
    out.heldAfterBrowserClose = at();

    // one photo: the zoom view does not number it; two: it does
    const words = () => ({title: $('rs-zoom-title').textContent, caption: $('rs-zoom-caption').textContent,
                          captionShown: $('rs-zoom-caption').offsetHeight > 0, steps: $('rs-view-next').offsetHeight > 0,
                          tools: $('rs-zoom-tools').offsetHeight > 0});
    await open('v');
    out.onePhoto = words();
    $('rs-zoom-live').textContent = '';
    panos();
    $('rs-look').click();                                   // back to the photo: hidden here, but wired the same
    await sleep(0);
    out.onePhotoBack = {said: $('rs-zoom-live').textContent, status: $('rs-zoom-status').textContent};
    press('Escape');
    await open('w');
    out.twoPhotos = words();
    press('Escape');

    // Every card rated in the zoom view opened from a, Hide decided on; then another tab clears some.
    const all = async () => {
      if ($('rs-hide').checked) $('rs-hide').click();
      store(rsEmptyState());
      await open('a');
      $('rs-hide').click();
      for (let i = 0; i < 5; i++) {
        press('1');
        await sleep(600);
      }
      return $('rs-zoom-title').textContent;
    };
    const cleared = (ids) => {
      const s = JSON.parse(localStorage.getItem(T.verdictKey));
      for (const id of ids) s.cards[id] = Object.assign({}, s.cards[id], {verdict: null, rated_at: null});
      store(s);
    };
    // timeCurrent: closing goes to a, which the browser has already given focus, so no focus event tells the timing
    out.endedOn = await all();
    cleared(['a']);
    let v = views();
    press('Escape');
    await sleep(600);
    out.backToOpener = {focus: at().focus, grown: grew(v, views())};
    // reopened on c before the close event: b, where closing would have gone, is neither timed nor scrolled to
    await all();
    cleared(['b', 'c']);
    v = views();
    let scrolls = 0;
    Element.prototype.scrollIntoView = () => { scrolls += 1; };
    $('rs-zoom').close();
    $('open-c').click();
    lateEvent();
    await sleep(600);
    out.reopenedOnC = {title: at().title, grown: grew(v, views()), scrolls};
    press('Escape');
    // every card decided, then Enter held on Close: focus goes to Export, which is pressed only by a new Enter
    await all();
    let exports = 0;
    document.addEventListener('click', (e) => {
      if (e.target !== $('rs-export')) return;
      e.stopImmediatePropagation();                         // counted, nothing downloaded
      exports += 1;
    }, true);
    $('rs-zoom-close').focus();
    press('Enter');
    for (let i = 0; i < 5; i++) press('Enter', {repeat: true});
    out.heldToExport = {focus: at().focus, exports};
    press('Enter');
    out.exportsOnNewEnter = exports;
''' + TAIL

# Where a photo's number is drawn: read from the layout, on cards with three photos, one photo, and a plain image.
BADGES = HEAD + r'''    await sleep(100);
    out.badges = [...document.querySelectorAll('.rs-viewbtn')].map((b) => {
      const n = b.querySelector('.rs-badge');
      const m = b.querySelector('img').getBoundingClientRect();
      const r = n && n.getBoundingClientRect();
      return {id: b.id, number: n && n.textContent, photo: [m.width > 50, m.height > 50],
              shown: !!r && r.width > 5 && r.height > 5,
              covers: !!r && r.left < m.right && r.right > m.left && r.top < m.bottom && r.bottom > m.top};
    });
''' + TAIL
SVG = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='400' height='200'%3E"
       "%3Crect width='400' height='200' fill='gray'/%3E%3C/svg%3E")
VIEW_CARDS = [{'id': c, 'label': 'Card ' + c, 'views': [{'img': SVG, 'alt': 'photo %d' % k, 'caption': ''}
                                                        for k in range(1, n + 1)]} for c, n in (('a', 3), ('b', 1))]

STEP_CARDS = [{'id': c, 'label': 'Card ' + c, 'img': SVG, 'alt': 'photo ' + c, 'pano_id': c} for c in 'abc'] + [
    {'id': c, 'label': 'Card ' + c, 'views': [{'img': SVG, 'alt': 'photo %d' % k, 'caption': 'aimed %d' % k,
                                               **({'pano_id': 'v'} if c == 'v' else {})}
                                              for k in range(1, n + 1)]} for c, n in (('v', 1), ('w', 2))]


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


def _page(driver, cards=None):
    """A page (five plain cards unless given), its storage seeded before rsMount runs, with driver appended."""
    page = rs.build_card_sheet(sheet=SHEET, title='Browser check', intro_html='<p>Rubric</p>', question='Is it level?',
                               verdicts=[('yes', 'Yes'), ('no', 'No'), ('cant_tell', "Can't tell")], bind=BIND,
                               cards=cards or [{'id': c, 'label': 'Card ' + c, 'img': 'img/%s.png' % c,
                                                'alt': 'photo ' + c} for c in CARDS])
    items = rs.items_sha([c['id'] for c in cards] if cards else CARDS, BIND)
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
    return page.replace('<script>\nrsMount(', seed, 1).replace('</body>', driver + '</body>', 1)


def _drive(tmp_path_factory, driver, cards=None):
    """What driver put in `out`, from one headless Chrome run of the page."""
    chrome = _chrome()
    if chrome is None:
        if os.environ.get('CI'):
            pytest.fail('Chrome is required under CI for the review-sheet browser test')
        pytest.skip('Chrome not installed')
    d = tmp_path_factory.mktemp('browser')
    page = d / 'page.html'
    page.write_text(_page(driver, cards), encoding='utf-8')
    # Reduced motion and a window taller than the page: nothing scrolls, smoothly or late, so no stray scroll event
    # (an input to the timing clock) lands in the idle window.
    args = [chrome, '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
            '--force-prefers-reduced-motion', '--window-size=1280,8000',
            '--virtual-time-budget=240000', '--dump-dom', page.as_uri()]
    if sys.platform.startswith('linux') and os.environ.get('CI'):
        args.insert(1, '--no-sandbox')    # unprivileged user namespaces are restricted on ubuntu-24.04 runners
    # A zone with no daylight saving and a positive offset, so the export's tz_offset_min sign is checked in CI too.
    env = dict(os.environ, TZ='Asia/Kolkata')
    # Headless Chrome now and then never exits (about 1 launch in 50 on a busy Mac, whatever the page): one more try,
    # with a new profile, for that only, and a warning, so a rising rate shows. A wrong or missing result is never retried.
    for attempt in (1, 2):
        try:
            r = subprocess.run(args[:-1] + ['--user-data-dir=' + str(d / ('profile%d' % attempt)), args[-1]],
                               capture_output=True, text=True, encoding='utf-8', timeout=CHROME_TIMEOUT_S, env=env)
            break
        except subprocess.TimeoutExpired:
            if attempt == 2:
                raise
            warnings.warn('headless Chrome did not exit in %d s; trying once more' % CHROME_TIMEOUT_S)
    m = re.search(r'<pre id="rs-test-result">RESULT(.*?)END</pre>', r.stdout, re.S)
    assert m, (r.returncode, r.stdout[-2000:], r.stderr[-2000:])
    out = json.loads(html.unescape(m.group(1)))
    assert 'error' not in out, out['error']
    return out


@pytest.fixture(scope='module')
def run(tmp_path_factory):
    return _drive(tmp_path_factory, DRIVER)


@pytest.fixture(scope='module')
def other_tab(tmp_path_factory):
    return _drive(tmp_path_factory, OTHER_TAB)


@pytest.fixture(scope='module')
def zoom_close(tmp_path_factory):
    return _drive(tmp_path_factory, ZOOM_CLOSE)


@pytest.fixture(scope='module')
def close_steps(tmp_path_factory):
    return _drive(tmp_path_factory, CLOSE_STEPS, STEP_CARDS)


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


def test_another_tabs_verdict_never_hides_the_card_the_rater_is_on(other_tab):
    """With Hide decided on, a card another tab decides stays shown here, with its verdict and its focus, while the
    rater is on it (focused, open in the zoom view, or shown by Back with focus in the bar) and hides when they move
    on; any other card hides at once, a highlighted one without focus included."""
    assert other_tab['otherRatesFocused'] == {'vis': ['c', 'd', 'e'], 'focus': 'c'}
    assert other_tab['otherVerdictShown'] == 1
    assert other_tab['otherRatesWhileBack'] == {'vis': ['b', 'e'], 'focus': None}
    assert other_tab['otherMovedOn'] == {'vis': ['e'], 'focus': 'e'}
    assert other_tab['otherRatesUnfocused'] == {'vis': [], 'focus': None}
    zoomed = other_tab['otherRatesZoomed']
    assert zoomed['vis'] == ['d', 'e'] and zoomed['open'] is True and 'Card d' in zoomed['title']
    stepped = other_tab['otherZoomStepped']
    assert stepped['vis'] == ['e'] and stepped['open'] is True and 'Card e' in stepped['title']


def test_another_tabs_save_never_shows_a_hidden_card(other_tab):
    """The last card, rated in the zoom view, hides in the grid while the view stays on it; a save from another tab
    does not show it again (review 3 N1)."""
    for step in ('lastRatedZoomed', 'otherSavesAfterLast'):
        assert other_tab[step]['vis'] == [] and other_tab[step]['open'] is True, step
        assert 'Card e' in other_tab[step]['title'], step


def test_another_tabs_verdict_is_announced_only_for_the_card_the_rater_is_on(other_tab):
    """A verdict set or cleared in another tab on the current card is announced, in the zoom view's live region when it
    is open; one on any other card is not (review 3 N3)."""
    assert other_tab['saidOnFocused'] == other_tab['saidOnOther'] == 'Card c: Yes, set in another tab.'
    assert other_tab['saidOnCleared'] == 'Card c: verdict cleared in another tab.'
    assert other_tab['saidInZoom'] == 'Card d: Yes, set in another tab.'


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


RATED = {'a': 'yes', 'b': 'no'}      # what ZOOM_CLOSE rates in the zoom view opened from a, before it closes on c


@pytest.mark.parametrize('how', ['esc', 'button', 'browser'])
def test_a_key_straight_after_the_zoom_view_closes_acts_on_the_card_it_ended_on(zoom_close, how):
    """The zoom view opened from a, rated a and b, and closed on c (on b, for 0) by Esc, its button or the browser. A
    key pressed before the browser's close event acts on that card and never on a, and the late event does not move
    focus or shut a view the key opened."""
    after = lambda k: zoom_close['after'][how + ' ' + k]     # noqa: E731
    digit = after('digit')['settled']
    assert digit['verdicts'] == dict(RATED, c='cant_tell') and digit['focus'] == 'd'
    clear = after('clear')['settled']
    assert clear['verdicts'] == {'a': 'yes'} and clear['focus'] == 'b'
    enter = after('enter')
    assert enter['settled']['verdicts'] == RATED and enter['settled']['title'] == 'Card c: zoom view'
    assert enter['next'] == dict(RATED, c='cant_tell')
    undo = after('undo')
    assert undo['settled']['verdicts'] == {'a': 'yes'} and undo['settled']['focus'] == 'b'
    assert undo['next'] == {'a': 'yes', 'b': 'cant_tell'}
    back = after('back')
    assert back['settled']['verdicts'] == RATED and back['settled']['focus'] == 'b'
    assert back['next'] == {'a': 'yes', 'b': 'cant_tell'}


@pytest.mark.parametrize('how', ['esc', 'button', 'browser'])
def test_closing_the_zoom_view_returns_focus_and_times_no_card_twice(zoom_close, how):
    """Focus goes to the card the view ended on, at once when the page closed it. The card that opened the view gets
    no extra timing view from the focus the browser gives it on the way."""
    runs = {k: zoom_close['after'][how + ' ' + k] for k in ('none', 'digit', 'clear', 'enter', 'undo', 'back')}
    assert runs['none']['settled']['focus'] == 'c' and runs['none']['settled']['verdicts'] == RATED
    if how != 'browser':
        assert {k: r['closed']['focus'] for k, r in runs.items()} == {k: 'b' if k == 'clear' else 'c' for k in runs}
    assert {k: r['grown'] for k, r in runs.items()} == {
        'none': {}, 'digit': {'d': 1}, 'clear': {}, 'enter': {}, 'undo': {'b': 1}, 'back': {'b': 1}}


def test_closing_on_a_card_back_went_to_keeps_it_shown(zoom_close):
    """With Hide decided on, Back in the zoom view shows a decided card; closing there keeps it shown, with focus."""
    assert 'Card d' in zoom_close['heldTitle']
    assert zoom_close['held']['focus'] == 'd' and zoom_close['held']['vis'] == CARDS


def test_closing_after_the_last_card_goes_to_export(zoom_close):
    """Closing after the last card is decided puts focus on Export, where a digit rates nothing; a view reopened on
    another card before the browser's close event closes to that card instead."""
    last = zoom_close['lastCard']
    assert set(last['before']) == set(CARDS)
    assert last['after']['verdicts'] == last['before'] and last['after']['focus'] == 'rs-export'
    assert zoom_close['reopened']['title'] == 'Card a: zoom view' and zoom_close['reopenedClosed']['focus'] == 'a'


def test_a_look_around_loading_after_the_close_changes_nothing(close_steps):
    """Closing destroys the look-around. One that finishes loading once the zoom view has shut does not hide its photo or
    report ready; opened, shut and reopened in one burst, the view loads its look-around."""
    assert close_steps['viewers'] == close_steps['destroyed'] == 1
    assert close_steps['lateLook'] == {'photoHidden': False, 'status': 'Loading look-around…'}
    assert close_steps['burst']['title'] == 'Card a: zoom view'
    assert close_steps['burst']['status'].startswith('Look-around ready')


def test_the_zoom_image_loading_after_the_close_does_not_lock_the_grid(close_steps):
    """The zoom image restarts the input lockout when it loads, but not once the view has shut, also
    before the browser's close event, where the close steps run and focus goes to the card it ended on."""
    assert close_steps['lockOnImage'] == 18
    assert close_steps['lockBefore'] == close_steps['lockAfter'] == 0
    assert close_steps['lockInGap'] == {'locked': 0, 'focus': 'c'}


def test_a_held_enter_opens_nothing(close_steps):
    """A repeated Enter, held since it closed the view or on a card's photo, does not open the zoom view, also after a
    close the browser made; a repeated Space is taken too. Nor does it press Export, where closing goes after the last
    card; a new Enter does."""
    assert close_steps['heldOnClose']['title'] is None and close_steps['heldOnClose']['focus'] == 'c'
    assert close_steps['heldSpaceTaken'] is True
    assert close_steps['heldOnPhoto']['title'] is None and close_steps['heldOnPhoto']['focus'] == 'w'
    assert close_steps['heldAfterBrowserClose']['title'] is None
    assert close_steps['heldAfterBrowserClose']['focus'] == 'c'
    assert close_steps['heldToExport'] == {'focus': 'rs-export', 'exports': 0}
    assert close_steps['exportsOnNewEnter'] == 1


def test_the_zoom_view_numbers_photos_only_when_there_are_several(close_steps):
    """A card with one photo has no photo number, step buttons or empty tools bar in the zoom view; its caption stays, and
    going back from the look-around to the photo does not announce a number."""
    assert close_steps['onePhoto'] == {'title': 'Card v: zoom view', 'caption': 'aimed 1', 'captionShown': True,
                                       'steps': False, 'tools': False}
    assert close_steps['onePhotoBack']['said'] == ''
    assert close_steps['onePhotoBack']['status'].startswith('Look-around cancelled')
    assert close_steps['twoPhotos'] == {'title': 'Card w: zoom view, photo 1 of 2', 'caption': 'Photo 1: aimed 1',
                                        'captionShown': True, 'steps': True, 'tools': True}


def test_closing_times_the_card_it_goes_to_and_reopening_times_no_other(close_steps):
    """Closing onto the card the browser already gave focus still makes it current for the timing. A view reopened on c
    before the close event gives b, where closing would have gone, no timing view and does not scroll to it."""
    assert 'Card w' in close_steps['endedOn']
    assert close_steps['backToOpener'] == {'focus': 'a', 'grown': {'a': 1}}
    assert close_steps['reopenedOnC'] == {'title': 'Card c: zoom view', 'grown': {'c': 1}, 'scrolls': 0}


def test_a_photo_number_never_covers_the_photo(tmp_path_factory):
    """On a card with several photos each number is shown and lies outside its photo; a card with one has no number."""
    badges = _drive(tmp_path_factory, BADGES, VIEW_CARDS)['badges']
    assert [(b['id'], b['number'], b['shown']) for b in badges] == [
        ('open-a', '1', True), ('open-a~2', '2', True), ('open-a~3', '3', True), ('open-b', None, False)]
    assert all(b['photo'] == [True, True] and not b['covers'] for b in badges), badges
