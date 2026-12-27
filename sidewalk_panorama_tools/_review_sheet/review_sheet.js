/**
 * Shared review-sheet logic (#222): verdict state, browser storage, keyboard rules, export,
 * and the DOM glue for pages built by scripts/review_sheet.py.
 *
 * The file is inlined into each built page (pages open from disk, where module imports do
 * not load), and the same file is required by tests/test_review_sheet.py under node. It has
 * no top-level side effects: the page calls rsMount(config) once.
 *
 * Pure functions (no DOM, tested under node): rsBootstrap, rsResolve, rsQueue, rsReplay,
 * rsUpdate, rsApply, rsView, rsHidePass, rsClickHides, rsNextUndecided, rsBack, rsBackHidden, rsLockView,
 * rsKeyAction, rsExport, rsOrphans,
 * the undo stack (rsUndoKey, rsUndoLoad, rsUndoPush, rsUndoPop, rsUndoAction), and
 * the page's own steps: rsCommit, rsOnStorage, rsKeyTarget, rsCloseDue, rsCloseFocus, rsIsLookKey, rsHeldPitch,
 * and for cards with several photos (views): rsViewDomId, rsStepView, rsHotSpots, rsPinLabel,
 * rsViewerConfig, rsFitBox, and the zoom view's rules: rsZoomLayout, rsZoomFocus, rsCloseView,
 * rsLookStep, rsStepCard, rsZoomSrc; export naming (rsExportName), the Hide decided key (rsUiKey),
 * carry-over at boot (rsCarryOver, rsLegacyState, rsCarryAtBoot, rsCarryMessage), and timing (#276 in
 * sidewalk-panorama-tools): rsTimeKey, rsTimeParse, rsTimeMerge, rsTimeSave, rsClockStep, rsSittingStep,
 * rsTimeCarry, rsTimeCarryAtBoot, rsTimer, rsTimingExport, rsVerdictThenTiming.
 *
 * Storage (all localStorage):
 *   reviewsheet:<sheet>:<items_sha>                  state for one item list
 *   reviewsheet:<sheet>:<items_sha>:corrupt-<time>   a stored value that could not be read
 *   reviewsheet-adjust:<sheet>                       slider values for this sheet
 *   reviewsheet-undo:<sheet>:<items_sha>             verdict undo stack (outside the state prefix, so
 *                                                    rsOrphans never reads it as earlier work)
 *   reviewsheet-prefs                                {shortcuts: bool, levelGrid?: bool}, for all sheets
 *   reviewsheet-ui:<sheet>                           {hideDecided: bool}: this sheet's Hide decided box
 *                                                    (outside the state prefix, so never an orphan)
 *   reviewsheet-time:<sheet>:<items_sha>             timing (rsTimeKey): never read or written by the
 *                                                    verdict paths, and outside the state prefix
 *   <cfg.legacyImport.key>                           a legacy page's saves (cw274-rate-<label>): read once,
 *                                                    never written or removed
 *
 * State: {cards: {id: {verdict, note, looked_around, adjust?, verdict_was?, rated_at?, carried?}},
 *         review_notes: {summary}, bind_sha?}.
 *   rated_at  ISO time of the card's last verdict change (rate or clear), stamped by rsCommit.
 *   carried   true when the verdict came from an earlier version of the page (rsCarryOver) or a legacy
 *             prefill (rsLegacyState); cleared when the rater changes the verdict, restored by undo.
 *   bind_sha  first 16 hex of sha256(bind), or null for a page without a bind; written on every save.
 *             Only states carrying this page's bind_sha are carried over (an old blob without it is not).
 * Later versions may only add fields.
 *
 * Config (rsMount): sheet, itemsSha, exportLabel (null or a string, e.g. the rater; rsExportName), exportFields
 * (copied into the export: export_version, rubric, bind_sha256_16, n_items, builder),
 * question, verdicts, panoDir, levelGrid, verdictAliases, bindSha, carryOver, inputLockMs? (ms; absent:
 * RS_INPUT_LOCK_MS), legacyImport?
 * ({key, shape}), views?, marks?, clean? (some photo has zoom_img_clean), lookOnDemand?, exportMeta?,
 * and cards: {id, label, img? (absent for a data: URI: read from the page's <img>), alt, caption?,
 * notice?, pano_id?, yaw?, pitch?, zoom_img?, zoom_img_clean?, views?}.
 *
 * Usage (node):
 *   const rs = require('./review_sheet.js');
 *   let s = rs.rsApply({cards: {}, review_notes: {summary: ''}},
 *                      {type: 'rate', id: 'p1', verdict: 'level', toggle: true});
 *   s.cards.p1.verdict;   // 'level'
 */

/**
 * Pannellum 2.5.7, the version SidewalkWebpage pins, loaded from jsDelivr on first zoom, with
 * subresource-integrity hashes (sha384 of build/pannellum.js and .css, checked 2026-12-11; a
 * headless run showed both load, verified, from a page opened from disk).
 */
const RS_PANNELLUM = 'https://cdn.jsdelivr.net/npm/pannellum@2.5.7/build/pannellum';
const RS_PANNELLUM_SRI = {
  js: 'sha384-ynERiwwVeRMDw4sOcewUSlt3GqiEr7HYphSk4Hh0iDivZBoXpRf7nC6ULoJ9mSxc',
  css: 'sha384-r9OnhfpOsYbUcBsiA2HDe+U8gpr4hjc6k0a3ClCY7/U6QYh+MugK4+LiX0fHWFpH',
};

/** Card defaults; every stored card is read over these. */
const RS_CARD = Object.freeze({verdict: null, note: '', looked_around: false});

/**
 * @param {string} sheet - The sheet slug.
 * @param {string} itemsSha - items_sha of the sheet's item list.
 * @returns {string} The state key.
 */
function rsStateKey(sheet, itemsSha) {
  return `reviewsheet:${sheet}:${itemsSha}`;
}

/** @returns {object} A fresh, empty state. */
function rsEmptyState() {
  return {cards: {}, review_notes: {summary: ''}};
}

function rsIsObject(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

/**
 * Reads a stored string as state. Unknown fields are kept (later versions may add them).
 * With verdict aliases (old value -> new value), a stored verdict that a sheet has since
 * renamed is read as its new value, and the card keeps the old one in `verdict_was` until it
 * is rated again, so the export can tell which answers were made under the earlier verdicts.
 * @param {string} raw
 * @param {Object<string, string>} [aliases]
 * @returns {object|null} The state, or null when the value cannot be read as state.
 *
 * @example
 * rsParse('{"cards":{"a":{"verdict":"level"}}}', {level: 'fine'}).cards.a
 * // -> {verdict: 'fine', verdict_was: 'level'}
 */
function rsParse(raw, aliases) {
  let v;
  try {
    v = JSON.parse(raw);
  } catch (e) {
    return null;
  }
  if (!rsIsObject(v)) return null;
  if (v.cards !== undefined && !rsIsObject(v.cards)) return null;
  if (v.review_notes !== undefined && !rsIsObject(v.review_notes)) return null;
  const cards = Object.assign({}, v.cards || {});
  for (const id of Object.keys(cards)) {
    if (!rsIsObject(cards[id])) return null;
    const was = cards[id].verdict;
    if (aliases && typeof was === 'string' && Object.prototype.hasOwnProperty.call(aliases, was) &&
        aliases[was] !== was) {
      cards[id] = Object.assign({}, cards[id], {verdict: aliases[was], verdict_was: was});
    }
  }
  return Object.assign({}, v, {cards,
                               review_notes: Object.assign({summary: ''}, v.review_notes || {})});
}

/**
 * Copies an unreadable stored value to `<key>:corrupt-<now>`, unless a backup already holds
 * the same bytes (so a value that keeps failing does not add a key per change). Throws when
 * the copy fails.
 * @param {Storage} storage
 * @param {string} key
 * @param {string} raw
 * @param {string} now
 * @returns {string} The backup key holding raw.
 */
function rsBackup(storage, key, raw, now) {
  const prefix = `${key}:corrupt-`;
  for (let i = 0; i < storage.length; i++) {
    const k = storage.key(i);
    if (k && k.startsWith(prefix) && storage.getItem(k) === raw) return k;
  }
  let k = prefix + now;
  for (let n = 2; storage.getItem(k) !== null; n++) k = `${prefix}${now}-${n}`;   // same millisecond (G6)
  storage.setItem(k, raw);
  return k;
}

/**
 * Opens a sheet's stored state. A value that cannot be read is copied to a backup key
 * before anything is written; if that copy fails, nothing is written and writable is false.
 * @param {Storage|null} storage
 * @param {string} key - rsStateKey(...).
 * @param {string} now - Timestamp for a backup key's suffix.
 * @returns {{state: object, writable: boolean, backupKey: string|null, error: string|null, fresh?: true}}
 *   error is null, 'unavailable' (storage blocked), 'backup-failed' or 'save-failed'; fresh is true
 *   only when nothing was stored under the key (the one moment carry-over may run).
 */
function rsBootstrap(storage, key, now, aliases) {
  const empty = rsEmptyState();
  if (!storage) return {state: empty, writable: false, backupKey: null, error: 'unavailable'};
  let raw;
  try {
    raw = storage.getItem(key);
  } catch (e) {
    return {state: empty, writable: false, backupKey: null, error: 'unavailable'};
  }
  if (raw === null) return {state: empty, writable: true, backupKey: null, error: null, fresh: true};
  const parsed = rsParse(raw, aliases);
  if (parsed) return {state: parsed, writable: true, backupKey: null, error: null};
  let backupKey;
  try {
    backupKey = rsBackup(storage, key, raw, now);
  } catch (e) {
    return {state: empty, writable: false, backupKey: null, error: 'backup-failed'};
  }
  try {
    storage.setItem(key, JSON.stringify(empty));
  } catch (e) {
    return {state: empty, writable: false, backupKey, error: 'save-failed'};
  }
  return {state: empty, writable: true, backupKey, error: null};
}

/**
 * Turns a click's toggle into an absolute action, against the state the rater is looking at:
 * clicking the chosen verdict becomes {type: 'clear'}, any other click a plain rate. Only
 * absolute actions are queued, so replaying them is idempotent (a toggle replayed on a base
 * where another tab already chose the same verdict would clear it).
 * @param {object} state - The page's in-memory state.
 * @param {object} action
 * @returns {object}
 */
function rsResolve(state, action) {
  if (action.type !== 'rate') return action;
  const at = action.at !== undefined ? {at: action.at} : {};   // rsCommit's stamp, kept through the resolve
  const cur = state.cards[action.id] && state.cards[action.id].verdict;
  if (action.toggle && cur === action.verdict) return Object.assign({type: 'clear', id: action.id}, at);
  return Object.assign({type: 'rate', id: action.id, verdict: action.verdict, adjust: action.adjust || null}, at);
}

/**
 * Adds an absolute action to the list not yet in storage, dropping an earlier one it
 * supersedes (same card and kind: a verdict, a note, looked-around; or the summary), so the
 * list stays short during an outage.
 * @param {object[]} pending
 * @param {object} action - From rsResolve.
 * @returns {object[]} A new list.
 */
function rsQueue(pending, action) {
  const kind = (a) => `${a.type === 'clear' || a.type === 'restore' ? 'rate' : a.type}:${a.id === undefined ? '' : a.id}`;
  return pending.filter((a) => kind(a) !== kind(action)).concat([action]);
}

/**
 * @param {object} base
 * @param {object[]} pending - Absolute actions.
 * @returns {object} base with every pending action applied.
 */
function rsReplay(base, pending) {
  return pending.reduce((s, a) => rsApply(s, a), base);
}

/**
 * Read-modify-write: replays the pending actions on the state as stored now (so two tabs keep
 * each other's cards), or on the in-memory state when nothing is stored. An unreadable stored
 * value is backed up first (rsBackup). On success the caller clears its pending list; on
 * failure ok is false and the state returned is the pending actions replayed on the fallback,
 * so nothing unsaved is lost and the next successful write lands all of it.
 * @param {Storage} storage
 * @param {string} key
 * @param {object[]} pending - Absolute actions not yet in storage (rsResolve, rsQueue).
 * @param {object} fallback - The page's in-memory state.
 * @param {string} now - ISO time: a backup key's suffix, and written as the state's saved_at (carry-over
 *   orders earlier versions by it, PR 243 review).
 * @param {Object<string, string>} [aliases]
 * @param {string|null} [bindSha] - When given (null included), written as the state's bind_sha.
 * @returns {{ok: boolean, state: object}}
 */
function rsUpdate(storage, key, pending, fallback, now, aliases, bindSha) {
  try {
    const raw = storage.getItem(key);
    let base = fallback;
    if (raw !== null) {
      const parsed = rsParse(raw, aliases);
      if (parsed) base = parsed;
      else rsBackup(storage, key, raw, now);
    }
    let next = Object.assign(rsReplay(base, pending), {saved_at: now});
    if (bindSha !== undefined) next = Object.assign({}, next, {bind_sha: bindSha});
    storage.setItem(key, JSON.stringify(next));
    return {ok: true, state: next};
  } catch (e) {
    return {ok: false, state: rsReplay(fallback, pending)};
  }
}

/**
 * Applies one change to a state and returns a new state (the input is not modified).
 * Actions:
 *   {type: 'rate', id, verdict, toggle, adjust, at?} - toggle (a click) clears a verdict already
 *     set; adjust is the slider values when any is off default, else null. The values are
 *     stamped on the card, and removed when the verdict is made at defaults or cleared.
 *     A rate or clear stores `at` as the card's rated_at (none without it) and drops `carried`.
 *   {type: 'clear', id, at?} (a no-op on a card already undecided), {type: 'note', id, text}, {type: 'looked', id},
 *   {type: 'restore', id, prev} - undo: verdict, adjust, verdict_was, rated_at and carried set back
 *     to prev's (null prev = undecided, none of them),
 *   {type: 'summary', text}
 * @param {object} state
 * @param {object} action
 * @returns {object}
 */
function rsApply(state, action) {
  const s = Object.assign({}, state, {cards: Object.assign({}, state.cards),
                                      review_notes: Object.assign({summary: ''}, state.review_notes)});
  if (action.type === 'summary') {
    s.review_notes.summary = String(action.text);
    return s;
  }
  const c = Object.assign({}, RS_CARD, s.cards[action.id]);
  if (action.type === 'rate' || action.type === 'clear' || action.type === 'restore') delete c.verdict_was;   // now a current answer
  // A clear of a card already undecided changes nothing: no rated_at is stamped (it would export, and act as
  // an explicit clear in carry-over) and no undo entry is made (PR 243 review).
  if (action.type === 'rate' || (action.type === 'clear' && c.verdict)) {
    // The rater's own verdict change: no longer a carried one; rated_at is the change's time (rsCommit's `at`).
    delete c.carried;
    if (typeof action.at === 'string') c.rated_at = action.at;
    else delete c.rated_at;
  }
  if (action.type === 'rate') {
    if (action.toggle && c.verdict === action.verdict) {
      c.verdict = null;
      delete c.adjust;
    } else {
      c.verdict = action.verdict;
      if (action.adjust) c.adjust = Object.assign({}, action.adjust);
      else delete c.adjust;
    }
  } else if (action.type === 'clear') {
    c.verdict = null;
    delete c.adjust;
  } else if (action.type === 'restore') {
    // Undo: the card's verdict fields exactly as they were (note and looked_around are untouched).
    const p = action.prev || {};
    c.verdict = p.verdict || null;
    if (c.verdict && rsIsObject(p.adjust)) c.adjust = Object.assign({}, p.adjust);
    else delete c.adjust;
    if (c.verdict && typeof p.verdict_was === 'string') c.verdict_was = p.verdict_was;
    if (typeof p.rated_at === 'string') c.rated_at = p.rated_at;
    else delete c.rated_at;
    if (p.carried === true) c.carried = true;
    else delete c.carried;
  } else if (action.type === 'note') {
    c.note = String(action.text);
  } else if (action.type === 'looked') {
    c.looked_around = true;
  } else {
    throw new Error(`rsApply: unknown action "${action.type}"`);
  }
  s.cards[action.id] = c;
  return s;
}

function rsDecided(state, id) {
  const c = state.cards[id];
  return !!(c && c.verdict);
}

/**
 * What a card shows, as the grid card (mode 'card') or in the zoom view (mode 'zoom').
 * Both views paint from this, so verdict, note, notice and state text always agree.
 * @param {object} state
 * @param {{id: string, label: string, notice?: string}} card
 * @param {'card'|'zoom'} mode
 * @param {{question: string, verdicts: Array<[string, string]>}} config
 * @returns {object}
 */
function rsView(state, card, mode, config) {
  const c = Object.assign({}, RS_CARD, state.cards[card.id]);
  const labels = Object.fromEntries(config.verdicts);
  const words = [c.verdict ? `decided: ${labels[c.verdict] || c.verdict}` : 'undecided'];
  if (c.verdict && c.carried) words.push('carried over');
  if (c.looked_around) words.push('looked around');
  if (c.verdict && c.adjust) words.push('rated with image adjustments on');
  const view = {
    mode,
    verdict: c.verdict,
    pressed: Object.fromEntries(config.verdicts.map(([v]) => [v, v === c.verdict])),
    note: c.note,
    notice: card.notice || '',
    stateText: words.join(' · '),
  };
  if (mode === 'zoom') {
    view.title = `${card.label}: zoom view`;
    view.legend = `${card.label}: ${config.question}`;
  } else {
    view.done = !!c.verdict;
  }
  return view;
}

/**
 * The cards a hide pass hides: every decided card when Hide decided is on. The page runs a
 * pass when the box is ticked, on Next undecided, on a digit-key advance and when a verdict
 * click hides its card (rsClickHides).
 * @param {object} state
 * @param {string[]} order - Card ids in page order.
 * @param {boolean} hideOn
 * @returns {string[]}
 */
function rsHidePass(state, order, hideOn) {
  return hideOn ? order.filter((id) => rsDecided(state, id)) : [];
}

/**
 * Whether a verdict click hides its card at once: Hide decided is on and the click left the card
 * decided (a re-click that cleared it keeps it shown). The page then moves focus to the next
 * undecided card, as a digit-key advance does.
 * @param {object} state - The state after the click.
 * @param {string} id
 * @param {boolean} hideOn
 * @returns {boolean}
 */
function rsClickHides(state, id, hideOn) {
  return !!hideOn && rsDecided(state, id);
}

/** Most verdict changes the undo stack keeps. */
const RS_UNDO_LIMIT = 500;

/**
 * @param {string} sheet
 * @param {string} itemsSha
 * @returns {string} The undo stack's storage key: outside `reviewsheet:<sheet>:`, so it is never an orphan.
 */
function rsUndoKey(sheet, itemsSha) {
  return `reviewsheet-undo:${sheet}:${itemsSha}`;
}

/**
 * Reads a stored undo stack; anything unreadable is an empty stack.
 * @param {string|null} raw
 * @returns {Array<{id: string, prev: object|null}>}
 */
function rsUndoLoad(raw) {
  let v;
  try {
    v = JSON.parse(raw);
  } catch (e) {
    return [];
  }
  if (!Array.isArray(v)) return [];
  return v.filter((u) => rsIsObject(u) && typeof u.id === 'string' && (u.prev === null || rsIsObject(u.prev)));
}

/**
 * Records one verdict change: the card's verdict fields before it. A change that left the verdict and
 * carried as they were records nothing (a repeat confirm, which only restamps rated_at, included: its
 * undo would show no change); a confirm of a carried verdict (a digit for the verdict already chosen,
 * which drops carried and restamps rated_at) is recorded.
 * @param {Array<object>} stack
 * @param {string} id
 * @param {object|undefined} before - The card before the change (state.cards[id]).
 * @param {object|undefined} after - The card after it.
 * @param {number} [limit]
 * @returns {Array<object>} A new stack, the oldest entries dropped past limit.
 *
 * @example
 * rsUndoPush([], 'c1', undefined, {verdict: 'yes'})   // [{id: 'c1', prev: null}]
 */
function rsUndoPush(stack, id, before, after, limit = RS_UNDO_LIMIT) {
  const was = (before && before.verdict) || null;
  const now = (after && after.verdict) || null;
  const time = before && typeof before.rated_at === 'string' ? before.rated_at : null;
  const carried = !!(before && before.carried === true);
  const carriedAfter = !!(after && after.carried === true);
  // A digit for a carried card's verdict confirms it (drops carried, restamps rated_at): the export
  // changes, so that is undoable too (PR 243 review). A repeat confirm moves only rated_at: an undo of it
  // would announce a change nobody can see, so it records nothing (PR 243 review 2).
  if (was === now && carried === carriedAfter) return stack;
  // null when there is nothing to put back; an undecided card that had a time or the flag records them too
  const prev = was || time || carried ? {verdict: was} : null;
  if (prev && was && rsIsObject(before.adjust)) prev.adjust = Object.assign({}, before.adjust);
  if (prev && was && typeof before.verdict_was === 'string') prev.verdict_was = before.verdict_was;
  if (time) prev.rated_at = time;
  if (carried) prev.carried = true;
  return stack.concat([{id, prev}]).slice(-limit);
}

/**
 * @param {Array<object>} stack
 * @returns {{stack: Array<object>, entry: object|null}} entry is null when there is nothing to undo.
 */
function rsUndoPop(stack) {
  if (!stack.length) return {stack, entry: null};
  return {stack: stack.slice(0, -1), entry: stack[stack.length - 1]};
}

/**
 * The absolute action that undoes an entry, committed like any other change.
 * @param {{id: string, prev: object|null}} entry
 * @returns {{type: 'restore', id: string, prev: object|null}}
 */
function rsUndoAction(entry) {
  return {type: 'restore', id: entry.id, prev: entry.prev ? Object.assign({}, entry.prev) : null};
}

/**
 * The next undecided card after fromId, wrapping around; fromId itself comes last.
 * @param {string[]} order
 * @param {object} state
 * @param {string|null} fromId - null starts at the first card.
 * @returns {string|null} null when every card is decided.
 */
function rsNextUndecided(order, state, fromId) {
  const n = order.length;
  const i0 = fromId == null ? -1 : order.indexOf(fromId);
  for (let k = 1; k <= n; k++) {
    const id = order[(i0 + k + n) % n];
    if (!rsDecided(state, id)) return id;
  }
  return null;
}

/**
 * Back to last rated (#276 in sidewalk-panorama-tools; button and key `b`): the decided card with the newest
 * rated_at older than fromId's, so repeated presses step further back. Ties on rated_at go by page order. Only
 * cards the rater decided count: a cleared card does not, a carried verdict only once confirmed (rsApply drops
 * carried then), and a decided card with no rated_at (saved before rated_at existed) cannot be placed, so it does
 * not either. From a card that does not count (an undecided one, say), the newest rated card. Reads only.
 * @param {object} state
 * @param {string[]} order
 * @param {string|null} fromId - The current card.
 * @returns {string|null} null when there is no earlier rated card.
 * @example rsBack({cards: {a: {verdict: 'y', rated_at: 'T1'}, b: {verdict: 'n', rated_at: 'T2'}}}, ['a', 'b'], null)
 * // 'b'
 */
function rsBack(state, order, fromId) {
  const keyOf = (id) => {
    const c = state.cards[id];
    return c && c.verdict && !c.carried && typeof c.rated_at === 'string' ? [c.rated_at, order.indexOf(id)] : null;
  };
  const older = (x, y) => x[0] < y[0] || (x[0] === y[0] && x[1] < y[1]);
  const from = fromId == null ? null : keyOf(fromId);
  let best = null;
  let bestKey = null;
  for (const id of order) {
    const k = keyOf(id);
    if (!k || (from && !older(k, from))) continue;
    if (!bestKey || older(bestKey, k)) {
      best = id;
      bestKey = k;
    }
  }
  return best;
}

/**
 * The hidden cards while one decided card is held shown: the hide pass, less that card. It is the card Back to
 * last rated went to, or the rater's current card when another tab decides it. The next Back, or the rater moving
 * on (a hide pass, or another card becoming current), hides it again.
 * @param {object} state
 * @param {string[]} order
 * @param {boolean} hideOn
 * @param {string} id - The card held shown.
 * @returns {string[]}
 */
function rsBackHidden(state, order, hideOn, id) {
  return rsHidePass(state, order, hideOn).filter((x) => x !== id);
}

/**
 * The verdict buttons' look during the input lockout (rsVerdictInputIgnored): locked while a verdict click or
 * key would be dropped, and for how much longer, so the page marks them (class rs-locked and aria-disabled) for
 * exactly that long. A dropped click is otherwise silent.
 * @param {number} t - Now (performance.now()).
 * @param {number} lockedUntil
 * @returns {{locked: boolean, remainingMs: number}}
 * @example rsLockView(1000, 1400)   // {locked: true, remainingMs: 400}
 */
function rsLockView(t, lockedUntil) {
  const locked = t < lockedUntil;
  return {locked, remainingMs: locked ? lockedUntil - t : 0};
}

const RS_NOT_TEXT = ['checkbox', 'radio', 'button', 'submit', 'reset', 'range', 'color', 'file', 'image'];
const RS_CONTROLS = ['BUTTON', 'A', 'INPUT', 'SELECT', 'TEXTAREA', 'SUMMARY'];

/**
 * What a key press does. A digit sets a verdict (1 = first) and asks to advance; 0 clears;
 * Enter opens the zoom view; Esc closes it. On a sheet with several photos per card, `m` toggles
 * the marks (ctx.marks), `[` and `]` step through the card's photos in the zoom view (ctx.views),
 * and `l` loads the look-around there (ctx.look). A digit never toggles. Keys are ignored in text
 * entry, with Ctrl/Alt/Meta, on key repeat and when shortcuts are off (Esc excepted), and
 * when there is no current card: the page passes the card that holds focus (and is shown),
 * or the zoom view's card, never a remembered one, so a key cannot change a hidden card.
 * Ctrl+Z (Cmd+Z, no Shift or Alt) is {type: 'undo'} outside text entry, shortcuts on or off.
 * `n` is Next undecided and `b` Back to last rated; ArrowLeft / ArrowRight step cards in the zoom view when
 * ctx.cardStep is set and no look-around is active (ctx.looking). Digits reach the first nine verdicts only.
 * @param {{key: string, repeat?: boolean, ctrlKey?: boolean, altKey?: boolean, metaKey?: boolean,
 *          targetTag?: string, targetType?: string, targetEditable?: boolean}} ev
 * @param {{shortcuts: boolean, zoomOpen: boolean, current: string|null,
 *          verdicts: Array<[string, string]>, cardStep?: boolean, looking?: boolean}} ctx
 * @returns {object|null} {type: 'rate', id, verdict, advance: true}, {type: 'clear', id},
 *   {type: 'open', id}, {type: 'close'}, {type: 'marks'}, {type: 'view', step: -1|1},
 *   {type: 'look'}, {type: 'next'}, {type: 'back'}, {type: 'card', step: -1|1}, {type: 'undo'} or null.
 */
function rsKeyAction(ev, ctx) {
  if (ev.key === 'Escape') return ctx.zoomOpen ? {type: 'close'} : null;
  const tag = (ev.targetTag || '').toUpperCase();
  const type = (ev.targetType || '').toLowerCase();
  const textEntry = ev.targetEditable || tag === 'TEXTAREA' || tag === 'SELECT' ||
                    (tag === 'INPUT' && !RS_NOT_TEXT.includes(type));
  // Ctrl+Z / Cmd+Z undoes the last verdict change, shortcuts on or off; in a text field it stays the
  // browser's own undo.
  if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && !ev.shiftKey && (ev.key === 'z' || ev.key === 'Z')) {
    return textEntry || ev.repeat ? null : {type: 'undo'};   // held keys undo once, not once per repeat
  }
  if (ev.repeat || ev.ctrlKey || ev.altKey || ev.metaKey || !ctx.shortcuts) return null;
  if (textEntry) return null;
  // Sheets with several photos per card (ctx.marks / ctx.views / ctx.look); off for every other sheet.
  if (ctx.marks && (ev.key === 'm' || ev.key === 'M')) return {type: 'marks'};
  if (ctx.views && ctx.zoomOpen && (ev.key === '[' || ev.key === ']')) {
    return {type: 'view', step: ev.key === '[' ? -1 : 1};
  }
  if (ctx.look && ctx.zoomOpen && (ev.key === 'l' || ev.key === 'L')) return {type: 'look'};
  // n: Next undecided, like the button. Arrows step cards in the zoom view (ctx.cardStep), but never
  // while a look-around is up (its own arrows turn the view) or on a slider (its arrows move it).
  if (ev.key === 'n' || ev.key === 'N') return {type: 'next'};
  if (ev.key === 'b' || ev.key === 'B') return {type: 'back'};
  if (ctx.cardStep && ctx.zoomOpen && !ctx.looking && type !== 'range' &&
      (ev.key === 'ArrowLeft' || ev.key === 'ArrowRight')) {
    return {type: 'card', step: ev.key === 'ArrowLeft' ? -1 : 1};
  }
  if (ctx.current == null) return null;
  if (/^[0-9]$/.test(ev.key)) {
    const d = Number(ev.key);
    if (d === 0) return {type: 'clear', id: ctx.current};
    if (d > ctx.verdicts.length) return null;
    return {type: 'rate', id: ctx.current, verdict: ctx.verdicts[d - 1][0], advance: true};
  }
  if (ev.key === 'Enter' && !ctx.zoomOpen && !RS_CONTROLS.includes(tag)) return {type: 'open', id: ctx.current};
  return null;
}

/** Default verdict-input lockout after a card is shown, in ms (build option input_lock_ms; 0 turns it off). */
const RS_INPUT_LOCK_MS = 400;

/**
 * Whether a verdict input (a verdict click, a digit key) is ignored. A verdict moves on to the next card,
 * so the second click of a double-click, or a held key, would rate the next card too (PR 243 review).
 * The page therefore ignores verdict input for a lockout after each card is shown (after it moves on,
 * and again once the zoom view's image has loaded: the DC G2 stage-2 rule, #246), and a key repeat
 * always. A click after the lockout counts, whatever the OS counts it as (a slow double-click setting
 * makes deliberate clicks multi-clicks).
 * @param {number} t - Now (performance.now()).
 * @param {number} lockedUntil - End of the lockout, on the same clock.
 * @param {boolean} [repeat] - The input is an auto-repeated key.
 * @returns {boolean}
 * @example rsVerdictInputIgnored(1000, 1400, false)   // true: inside the lockout
 */
function rsVerdictInputIgnored(t, lockedUntil, repeat) {
  return !!repeat || t < lockedUntil;
}

/**
 * The export: the seven keys of the NoSidewalk export on #221, in its order. A card has
 * verdict, note and looked_around, plus adjust when it was rated with a slider off default,
 * rated_at when the card has one, and carried: true for a decided card carried over unchanged.
 * @param {object} state
 * @param {{sheet: string, itemsSha: string, order: string[], adjustments: object, now: string,
 *          verdictAliases?: object, exportMeta?: object}} meta  With aliases, the export adds
 *          `verdict_aliases` (the map), and a card read under an old value carries `verdict_was`.
 *          With timing (rsTimingExport), the export adds it as `timing`, after cards and verdict_aliases.
 *          With exportFields (the page config's, #276), the export adds export_version, rubric,
 *          bind_sha256_16, n_items and builder, in that order, after timing.
 *          With exportMeta, the export adds it as `meta` (last).
 * @returns {object}
 */
function rsExport(state, meta) {
  const cards = {};
  const verdicts = {};
  for (const id of meta.order) {
    const c = state.cards[id];
    if (!c) continue;
    const out = {verdict: c.verdict || null, note: c.note || '', looked_around: !!c.looked_around};
    if (out.verdict && rsIsObject(c.adjust)) out.adjust = Object.assign({}, c.adjust);
    if (out.verdict && typeof c.verdict_was === 'string') out.verdict_was = c.verdict_was;
    if (typeof c.rated_at === 'string') out.rated_at = c.rated_at;
    if (out.verdict && c.carried === true) out.carried = true;
    cards[id] = out;
    verdicts[id] = out.verdict;
  }
  return Object.assign({
    sheet: meta.sheet,
    items_sha256_16: meta.itemsSha,
    exported_at: meta.now,
    image_adjustments: Object.assign({}, meta.adjustments),
    review_notes: {summary: (state.review_notes && state.review_notes.summary) || ''},
    verdicts,
    cards,
  }, meta.verdictAliases && Object.keys(meta.verdictAliases).length
    ? {verdict_aliases: Object.assign({}, meta.verdictAliases)} : {},
  rsIsObject(meta.timing) ? {timing: JSON.parse(JSON.stringify(meta.timing))} : {},
  rsIsObject(meta.exportFields) ? Object.fromEntries(['export_version', 'rubric', 'bind_sha256_16', 'n_items', 'builder']
    .filter((k) => meta.exportFields[k] !== undefined)
    .map((k) => [k, JSON.parse(JSON.stringify(meta.exportFields[k]))])) : {},
  rsIsObject(meta.exportMeta) ? {meta: JSON.parse(JSON.stringify(meta.exportMeta))} : {});
}

/**
 * Element id of a card's photo k (1-based); the twin of review_sheet.py view_dom_id. Photo 1
 * keeps the card's plain ids, so every single-image path still finds it.
 * @param {string} prefix - e.g. 'open-', 'img-'.
 * @param {string} id - The card id.
 * @param {number} k
 * @returns {string}
 * @example rsViewDomId('img-', 'c002', 3)   // 'img-c002~3'
 */
function rsViewDomId(prefix, id, k) {
  return k === 1 ? prefix + id : `${prefix}${id}~${k}`;
}

/**
 * The photo `[` or `]` moves to: one step, held at the first and last photo (no wrap, so the
 * rater always knows which end they are at).
 * @param {number} k - Current photo, 1-based.
 * @param {number} n - Photos on the card.
 * @param {number} step - -1 or +1.
 * @returns {number}
 */
function rsStepView(k, n, step) {
  return Math.min(Math.max(k + step, 1), n);
}

/**
 * A view's pins as Pannellum hot spots, each drawn as a label that always shows its text (a gate's
 * letter and distance). Pannellum's default info sprite is an "i" whose text shows only on hover
 * (review 1 S7); with cssClass and createTooltipFunc it draws neither the sprite nor that tooltip.
 * @param {Array<{yaw: number, pitch: number, text: string}>} pins
 * @returns {Array<object>}
 * @example rsHotSpots([{yaw: 12, pitch: -5, text: 'A, 6 m'}])[0].createTooltipArgs   // 'A, 6 m'
 */
function rsHotSpots(pins) {
  return (pins || []).map((p) => ({yaw: p.yaw, pitch: p.pitch, type: 'info', cssClass: 'rs-pin',
                                   createTooltipFunc: rsPinLabel, createTooltipArgs: String(p.text)}));
}

/**
 * Pannellum's createTooltipFunc for a pin: the text in a span, set as text, never parsed as HTML
 * (review 1 N6), and the same text as the pin's accessible name.
 * @param {Element} div - The hot spot's element.
 * @param {string} text
 */
function rsPinLabel(div, text) {
  const span = div.ownerDocument.createElement('span');
  span.textContent = text;
  div.appendChild(span);
  div.setAttribute('role', 'img');
  div.setAttribute('aria-label', text);
}

/**
 * Pannellum's options for a card's (or photo's) look-around: it opens at the view's own yaw and
 * pitch, the pitch held at 0 while the level grid is shown, with the view's pins.
 * @param {{yaw?: number, pitch?: number, pins?: Array<object>}} shown - The card, or photo k.
 * @param {string} src - The panorama's data: URI.
 * @param {boolean} levelGrid - The sheet has the level grid.
 * @param {boolean} gridOn - The rater's grid toggle.
 * @returns {object}
 */
function rsViewerConfig(shown, src, levelGrid, gridOn) {
  return {type: 'equirectangular', panorama: src, autoLoad: true, yaw: shown.yaw || 0,
          pitch: rsHeldPitch(levelGrid, gridOn, shown.pitch || 0) ?? (shown.pitch || 0),
          hfov: 100, minHfov: 20, showZoomCtrl: true, showFullscreenCtrl: false, compass: false,
          hotSpots: rsHotSpots(shown.pins)};
}

/**
 * Where an image drawn with object-fit: contain sits inside its box, so an overlay can match it.
 * @returns {{left: number, top: number, width: number, height: number}}
 * @example rsFitBox(200, 100, 50, 50)   // {left: 50, top: 0, width: 100, height: 100}
 */
function rsFitBox(boxW, boxH, imgW, imgH) {
  if (!(boxW > 0 && boxH > 0 && imgW > 0 && imgH > 0)) return {left: 0, top: 0, width: boxW, height: boxH};
  const sc = Math.min(boxW / imgW, boxH / imgH);
  const width = imgW * sc;
  const height = imgH * sc;
  return {left: (boxW - width) / 2, top: (boxH - height) / 2, width, height};
}

/**
 * Other stored work for this sheet: states under another item list, and backups. Nothing
 * is deleted; the page offers them for download.
 * @param {Storage} storage
 * @param {string} sheet
 * @param {string} currentKey - This item list's state key, which is skipped.
 * @returns {Array<{key: string, backup: boolean, decided: number|null, raw: string}>}
 *   decided is null for a backup or a value that cannot be read.
 */
function rsOrphans(storage, sheet, currentKey, aliases) {
  const prefix = `reviewsheet:${sheet}:`;
  const out = [];
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i);
    if (!key || !key.startsWith(prefix) || key === currentKey) continue;
    const raw = storage.getItem(key);
    const backup = key.includes(':corrupt-');
    const parsed = backup ? null : rsParse(raw, aliases);
    const decided = parsed ? Object.values(parsed.cards).filter((c) => c.verdict).length : null;
    out.push({key, backup, decided, raw});
  }
  return out.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
}

/**
 * One change, as the page commits it: resolve and queue the action, then save the queue
 * (replayed on the stored state) when storage is writable. The queue clears only when a
 * write succeeds; when storage is not writable it is kept, so a storage event can replay it.
 * A rate or clear is stamped with `at: now`, which rsApply stores as the card's rated_at.
 * @param {{state: object, pending: object[], writable: boolean, saveFailed: boolean,
 *          aliases?: object, bindSha?: string|null}} model  bindSha, when given, is written on every save.
 * @param {object} action
 * @param {Storage|null} storage
 * @param {string} key
 * @param {string} now - ISO time.
 * @returns {{state: object, pending: object[], writable: boolean, saveFailed: boolean,
 *            failedNow: boolean, recovered: boolean}}
 */
function rsCommit(model, action, storage, key, now) {
  const stamped = action.type === 'rate' || action.type === 'clear' ? Object.assign({}, action, {at: now}) : action;
  const pending = rsQueue(model.pending, rsResolve(model.state, stamped));
  if (!model.writable) {
    return Object.assign({}, model, {state: rsReplay(model.state, pending), pending, failedNow: false, recovered: false});
  }
  const r = rsUpdate(storage, key, pending, model.state, now, model.aliases, model.bindSha);
  return Object.assign({}, model, {
    state: r.state, pending: r.ok ? [] : pending, saveFailed: !r.ok,
    failedNow: !r.ok && !model.saveFailed, recovered: r.ok && model.saveFailed});
}

/**
 * The state after another tab's write: the incoming value with this tab's unsaved actions on
 * top, or null when the value cannot be read (then the page keeps what it has).
 * @param {string|null} newValue
 * @param {object[]} pending
 * @returns {object|null}
 */
function rsOnStorage(newValue, pending, aliases) {
  const s = newValue == null ? null : rsParse(newValue, aliases);
  return s ? rsReplay(s, pending) : null;
}

/**
 * The card a key acts on: the zoom view's card while it is open, else the card holding focus
 * if it is shown, else none. Never a remembered card, so a key cannot change a hidden card.
 * @param {{zoomOpen: boolean, zoomId: string|null, focusCardId: string|null, focusCardHidden: boolean}} f
 * @returns {string|null}
 */
function rsKeyTarget(f) {
  if (f.zoomOpen) return f.zoomId;
  return f.focusCardId != null && !f.focusCardHidden ? f.focusCardId : null;
}

/**
 * Whether the zoom view has shut and its close steps have not run yet. False once they have (they clear zoomId)
 * and while the view is open, so a close event that comes late, or after a reopening, does nothing.
 * @param {{open: boolean, zoomId: string|null}} f
 * @returns {boolean}
 * @example rsCloseDue({open: false, zoomId: 'c1'})   // true
 */
function rsCloseDue(f) {
  return !f.open && f.zoomId != null;
}

/**
 * Where focus goes when the zoom view closes: Export only when the close came from deciding
 * the last card; otherwise the card that was open, or if it is hidden the next undecided card
 * that is shown, or Next undecided.
 * @returns {string} An element id.
 */
function rsCloseFocus(closedId, toExport, state, order, hidden) {
  if (toExport) return 'rs-export';
  if (!hidden.has(closedId)) return 'open-' + closedId;
  const nx = rsNextUndecided(order, state, closedId);
  return nx != null && !hidden.has(nx) ? 'open-' + nx : 'rs-next';
}

/**
 * What the zoom view shows for a card or photo. The tools bar holds the photo steps (cards with views)
 * and Look around, and is hidden only when it has neither (review 1 B1); a card's aside shows with or
 * without views (N11); the stage is tabbable at once only where the look-around loads at once (N6).
 * @param {{views: boolean, lookOnDemand: boolean, lookable: boolean, aside: boolean, caption: boolean}} z
 * @returns {{viewbar: boolean, look: boolean, tools: boolean, aside: boolean, caption: boolean, viewerTab: number}}
 *   true where that part shows; viewerTab is the stage's tabIndex until a look-around loads
 * @example rsZoomLayout({views: false, lookOnDemand: true, lookable: true, aside: false, caption: false}).tools  // true
 */
function rsZoomLayout(z) {
  const look = !!(z.lookOnDemand && z.lookable);
  return {viewbar: !!z.views, look, tools: !!z.views || look, aside: !!z.aside, caption: !!(z.views && z.caption),
          viewerTab: z.lookOnDemand ? -1 : 0};
}

/**
 * Where focus goes after the zoom view opens or changes (review 1 S6, N6; review 2 N8). With keep (a step
 * or the look toggle made from a zoom-view button), focus stays on that button unless it is now
 * disabled or hidden; a step button that is goes to the other step button. Otherwise the stage, except
 * on a look-on-demand sheet while only the photo shows: the zoom view's heading.
 * @param {{keep: boolean, active: string|null, unusable: Set<string>, lookOnDemand: boolean, looking: boolean}} f
 *   active: the focused zoom-view element before the change (null for none or the stage); unusable: the
 *   buttons disabled or hidden after it
 * @returns {string} an element id: active itself, a step button, 'rs-zoom-title' or 'rs-viewer'
 */
function rsZoomFocus(f) {
  if (f.keep && f.active != null) {
    if (!f.unusable.has(f.active)) return f.active;
    const steps = ['rs-view-prev', 'rs-view-next'];
    if (steps.includes(f.active)) {
      const other = steps.find((x) => x !== f.active);
      if (!f.unusable.has(other)) return other;
    }
  }
  return f.lookOnDemand && !f.looking ? 'rs-zoom-title' : 'rs-viewer';
}

/**
 * The photo whose button gets focus when the zoom view closes: the one that opened it, if the view
 * closes on that card (review 1 N4), else the card's first.
 * @returns {number}
 */
function rsCloseView(closedId, openerId, openerK) {
  return closedId === openerId ? openerK : 1;
}

/**
 * The look-around's phase ('photo', 'loading', 'look') after a press of Look around (or L) or a viewer
 * event, and what the page does: 'start' a load, 'cancel' a pending one, go 'back' to the photo, or
 * 'drop' a failed viewer, whose error box would stay over the photo (review 2 N5).
 * @param {string} phase
 * @param {string} ev  'press', 'loaded' or 'failed'
 * @returns {{phase: string, act: string|null}}
 * @example rsLookStep('loading', 'press')   // {phase: 'photo', act: 'cancel'}
 */
function rsLookStep(phase, ev) {
  if (ev === 'press') {
    if (phase === 'photo') return {phase: 'loading', act: 'start'};
    return {phase: 'photo', act: phase === 'loading' ? 'cancel' : 'back'};
  }
  if (ev === 'loaded') return phase === 'loading' ? {phase: 'look', act: null} : {phase, act: null};
  if (ev === 'failed') return {phase: 'photo', act: 'drop'};
  return {phase, act: null};
}

/** Keys that move Pannellum's view; only these (or a drag or wheel) count as looking around. */
const RS_LOOK_KEYS = ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', '+', '-', '=', '_',
                      'w', 'a', 's', 'd', 'W', 'A', 'S', 'D'];

/** @param {string} key @returns {boolean} */
function rsIsLookKey(key) {
  return RS_LOOK_KEYS.includes(key);
}

/**
 * The pitch the look-around must be put back to, or null to leave it. The level grid's lines are
 * true only at zero pitch, so while they are shown the view is held level (closing check 1);
 * turning them off frees pitch.
 * @param {boolean} levelGrid  the sheet has the level grid at all
 * @param {boolean} gridOn     the rater's toggle
 * @param {number} pitch       the viewer's current pitch, degrees
 * @returns {number|null}
 */
function rsHeldPitch(levelGrid, gridOn, pitch) {
  return levelGrid && gridOn && pitch !== 0 ? 0 : null;
}

/**
 * The export's file name: `<sheet>[__<label>]__<YYYY-MM-DD_HHMM>.json`, local time at export, so every
 * download names its task and when it was made. Characters outside [A-Za-z0-9._-] become '_'.
 * @param {string} sheet
 * @param {string|null} label - e.g. the rater; null or '' leaves it out.
 * @param {Date} date
 * @returns {string}
 * @example rsExportName('ns_stretch_220', 'rater1', new Date(2026, 11, 15, 9, 5))
 * // 'ns_stretch_220__rater1__2026-12-15_0905.json'
 */
function rsExportName(sheet, label, date) {
  const clean = (s) => String(s).replace(/[^A-Za-z0-9._-]/g, '_');
  const p = (n) => String(n).padStart(2, '0');
  const stamp = `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())}_${p(date.getHours())}${p(date.getMinutes())}`;
  return `${clean(sheet)}${label ? '__' + clean(label) : ''}__${stamp}.json`;
}

/**
 * @param {string} sheet
 * @returns {string} Where the sheet's Hide decided box is remembered: outside `reviewsheet:<sheet>:`, so
 *   rsOrphans never reads it as earlier work.
 */
function rsUiKey(sheet) {
  return `reviewsheet-ui:${sheet}`;
}

/**
 * Whether a card is worth carrying: it has a verdict, a note, or a rated_at (a verdict the rater cleared
 * is a decision too: it must beat an older verdict from another version, not resurrect it).
 */
function rsCarryable(c) {
  return rsIsObject(c) && (!!c.verdict || (typeof c.note === 'string' && c.note !== '') ||
                           typeof c.rated_at === 'string');
}

/**
 * Whether candidate b beats a (b comes later in the list). When both have a rated_at, the newer wins
 * outright (a later clear beats an earlier verdict); then a card with a rated_at beats one without (a
 * timestamped clear beats an untimestamped verdict: a legacy prefill or a save from before rated_at
 * existed, PR 243 review); then a decided card beats an undecided one; then the later one.
 */
function rsCarryBeats(a, b) {
  const ta = typeof a.rated_at === 'string' && a.rated_at ? a.rated_at : null;
  const tb = typeof b.rated_at === 'string' && b.rated_at ? b.rated_at : null;
  if (ta && tb && ta !== tb) return tb > ta;
  if (!!ta !== !!tb) return !!tb;
  if (!!a.verdict !== !!b.verdict) return !!b.verdict;
  return true;
}

/** A stored state's saved_at (rsUpdate's time of the last save), '' when it has none. */
function rsSavedAt(s) {
  return s && typeof s.saved_at === 'string' ? s.saved_at : '';
}

/**
 * Carries verdicts over from earlier versions of the same page (same sheet, same bind, another item
 * list: a rebuild that added or dropped cards). Per card on this page, the best candidate across the
 * states wins whole, note included (rsCarryBeats; "later" is later in orphanStates); cards not on this
 * page are dropped, and so are cards with no verdict, note or rated_at. A winner with a verdict is
 * marked carried: true; a winner the rater had cleared comes over undecided and not carried.
 * The review summary comes from the most recently saved state (saved_at) among those with a summary,
 * then the newest rated_at, then the one that won the most cards.
 * @param {object[]} orphanStates - Parsed states (rsParse), in order.
 * @param {string[]} cardIds - This page's card ids.
 * @returns {{cards: Object<string, object>, n: number, notes: number, summary: string}} n counts the
 *   decided cards carried, notes the carried cards with a note.
 * @example rsCarryOver([{cards: {a: {verdict: 'yes'}, gone: {verdict: 'no'}}}], ['a', 'b']).cards
 * // {a: {verdict: 'yes', carried: true}}
 */
function rsCarryOver(orphanStates, cardIds) {
  const cards = {};
  const wins = orphanStates.map(() => 0);
  for (const id of cardIds) {
    let best = null;
    let bestI = -1;
    orphanStates.forEach((s, i) => {
      const c = s && rsIsObject(s.cards) ? s.cards[id] : undefined;
      if (!rsCarryable(c)) return;
      if (best === null || rsCarryBeats(best, c)) {
        best = c;
        bestI = i;
      }
    });
    if (!best) continue;
    wins[bestI] += 1;
    const out = Object.assign({}, best);
    if (out.verdict) out.carried = true;
    else delete out.carried;
    cards[id] = out;
  }
  // The summary: newest rated_at in the state, else most cards won; only states that have one.
  let pick = -1;
  let pickKey = null;
  orphanStates.forEach((s, i) => {
    const text = s && rsIsObject(s.review_notes) && typeof s.review_notes.summary === 'string' ? s.review_notes.summary : '';
    if (!text) return;
    const times = Object.values(rsIsObject(s.cards) ? s.cards : {})
      .map((c) => (rsIsObject(c) && typeof c.rated_at === 'string' ? c.rated_at : '')).filter(Boolean).sort();
    const k = [rsSavedAt(s), times.length ? times[times.length - 1] : '', wins[i]];
    if (pick < 0 || k[0] > pickKey[0] || (k[0] === pickKey[0] && (k[1] > pickKey[1] ||
                                                                (k[1] === pickKey[1] && k[2] >= pickKey[2])))) {
      pick = i;
      pickKey = k;
    }
  });
  const vals = Object.values(cards);
  return {cards, n: vals.filter((c) => c.verdict).length, notes: vals.filter((c) => c.note).length,
          summary: pick < 0 ? '' : orphanStates[pick].review_notes.summary};
}

/**
 * The banner after a carry-over, named by what came: verdicts, notes and the review notes.
 * @param {{fromOrphans: number, fromLegacy: number, notes?: number, summary?: boolean,
 *          dropped?: number}} c - rsCarryAtBoot's result.
 * @returns {string} '' when nothing worth naming came over.
 * @example rsCarryMessage({fromOrphans: 0, fromLegacy: 0, notes: 2})
 * // 'Carried over 2 notes from an earlier version of this page.'
 */
function rsCarryMessage(c) {
  const n = c.fromOrphans + c.fromLegacy;
  const parts = [];
  if (n) parts.push(`${n} verdict${n === 1 ? '' : 's'}`);
  if (c.notes) parts.push(`${c.notes} note${c.notes === 1 ? '' : 's'}`);
  if (c.summary) parts.push('the review notes');
  const d = c.dropped || 0;
  const left = d ? `${d} earlier verdict${d === 1 ? ' was' : 's were'} not among this sheet's answers and ` +
                   `${d === 1 ? 'was' : 'were'} left out.` : '';
  if (!parts.length) return left;
  const list = parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`;
  return `Carried over ${list} from an earlier version of this page.${left ? ' ' + left : ''}`;
}

/**
 * A legacy page's saved verdicts as a state. Shape 'cw274_v1' is RampNet score_274.py's crosswalk rating
 * pages, saved under `cw274-rate-<label>` as {card_id: {verdict, note, rated_at}}: an empty verdict
 * becomes null; rated_at "prefill" (a seeded, unconfirmed verdict) marks the card carried: true with no
 * rated_at; another rated_at that parses as a time is kept (as ISO), anything else is dropped. Values
 * pass through the verdict aliases as stored work does. The legacy undo stack is not read.
 *
 * Reachability (checked 2026-12-15 in Chrome 158 with a throwaway profile): file:// pages in different
 * folders share one localStorage (location.origin is "file://"), so a new page opened from any folder
 * can read an older page's saves. Raters used Chrome; other browsers were not checked.
 * @param {string|null} raw - The legacy key's stored value.
 * @param {string} shape - Only 'cw274_v1'.
 * @param {Object<string, string>} [aliases]
 * @returns {object|null} A state, or null for an unknown shape or an unreadable value.
 * @example rsLegacyState('{"c1":{"verdict":"yes","note":"","rated_at":"prefill"}}', 'cw274_v1').cards.c1
 * // {verdict: 'yes', note: '', looked_around: false, carried: true}
 */
function rsLegacyState(raw, shape, aliases) {
  if (shape !== 'cw274_v1' || raw == null) return null;
  let v;
  try {
    v = JSON.parse(raw);
  } catch (e) {
    return null;
  }
  if (!rsIsObject(v)) return null;
  const cards = {};
  for (const [id, e] of Object.entries(v)) {
    if (!rsIsObject(e)) continue;
    const c = {verdict: typeof e.verdict === 'string' && e.verdict ? e.verdict : null,
               note: typeof e.note === 'string' ? e.note : '', looked_around: false};
    if (e.rated_at === 'prefill') c.carried = true;
    else if ((typeof e.rated_at === 'string' || typeof e.rated_at === 'number') && e.rated_at !== '' &&
             !Number.isNaN(new Date(e.rated_at).getTime())) {
      c.rated_at = new Date(e.rated_at).toISOString();
    }
    cards[id] = c;
  }
  return rsParse(JSON.stringify({cards, review_notes: {summary: ''}}), aliases);
}

/**
 * The state a page starts from when nothing is stored under its own key yet: verdicts carried over from
 * same-sheet states with this page's bind_sha (o.carryOver; never when bindSha is null), then the legacy key's (o.legacy) filling
 * cards still undecided. It only reads: the caller writes the result to its own key, once, and no other
 * key is ever changed. Call it only when rsBootstrap reported fresh.
 * @param {Storage} storage
 * @param {{sheet: string, key: string, bindSha: string|null, carryOver: boolean,
 *          legacy?: {key: string, shape: string}|null, aliases?: object, order: string[],
 *          verdicts?: string[]}} o  verdicts: this sheet's values; any other carried verdict is left out.
 * @returns {{state: object, fromOrphans: number, fromLegacy: number, dropped: number, notes: number,
 *            summary: boolean}|null}
 *   null when nothing is carried or left out; fromOrphans / fromLegacy count verdicts, dropped the
 *   verdicts left out as not this sheet's, notes the cards with a note.
 */
function rsCarryAtBoot(storage, o) {
  let merged = {};
  let fromOrphans = 0;
  let fromLegacy = 0;
  let summary = '';
  let dropped = 0;
  const droppedIds = new Set();   // cards whose earlier verdict was left out: the legacy key never fills them
  // A verdict this sheet does not have (a missing alias, a changed rubric) is left out, never carried
  // silently: the card keeps only its note, undecided, and the banner counts it (PR 243 review).
  const known = Array.isArray(o.verdicts) ? new Set(o.verdicts) : null;
  const sanitize = (cards) => {
    const out = {};
    for (const [id, c] of Object.entries(cards)) {
      if (!known || !c.verdict || known.has(c.verdict)) {
        out[id] = c;
        continue;
      }
      dropped += 1;
      droppedIds.add(id);
      if (typeof c.note === 'string' && c.note) out[id] = {verdict: null, note: c.note, looked_around: !!c.looked_around};
    }
    return out;
  };
  // Only with a bind: without one, the card id alone would match, and ids are often positional (c001...),
  // so a re-sampled or re-imaged page would get another item's verdicts (PR 243 review).
  if (o.carryOver && typeof o.bindSha === 'string' && o.bindSha) {
    const states = rsOrphans(storage, o.sheet, o.key, o.aliases)
      .filter((x) => !x.backup)
      .map((x) => rsParse(x.raw, o.aliases))
      .filter((s) => s && s.bind_sha !== undefined && s.bind_sha === o.bindSha)
      .map((s, i) => [s, i])
      // oldest save first, so "later" in rsCarryOver is the newer version, not storage key order
      .sort((x, y) => rsSavedAt(x[0]).localeCompare(rsSavedAt(y[0])) || x[1] - y[1])
      .map((x) => x[0]);
    const r = rsCarryOver(states, o.order);
    merged = sanitize(r.cards);
    fromOrphans = Object.values(merged).filter((c) => c.verdict).length;
    summary = r.summary;
  }
  if (o.legacy && o.legacy.key) {
    let raw = null;
    try { raw = storage.getItem(o.legacy.key); } catch (e) { /* none */ }
    const ls = rsLegacyState(raw, o.legacy.shape, o.aliases);
    // Only cards still open: not decided or cleared on an earlier version, and not one whose earlier verdict
    // was left out (an older legacy verdict would come back under it, and be counted twice) (PR 243 review 2).
    const open = (id) => !droppedIds.has(id) &&
      !(merged[id] && (merged[id].verdict || typeof merged[id].rated_at === 'string'));
    const lcards = ls ? sanitize(Object.fromEntries(o.order.filter((id) => rsIsObject(ls.cards[id]) && open(id))
                                                     .map((id) => [id, ls.cards[id]]))) : {};
    for (const id of ls ? o.order : []) {
      const c = lcards[id];
      if (!rsCarryable(c)) continue;
      const cur = merged[id];
      // fills a card still undecided, but never one the rater cleared on this module (it has a rated_at)
      if (!cur || (!cur.verdict && c.verdict && typeof cur.rated_at !== 'string')) {
        // the legacy verdict fills it; a note or look-around made on this module stays (PR 243 review)
        merged[id] = cur ? Object.assign({}, c, {note: cur.note || c.note,
                                                 looked_around: !!(cur.looked_around || c.looked_around)})
                         : Object.assign({}, c);
        if (c.verdict) fromLegacy += 1;
      }
    }
  }
  if (!Object.keys(merged).length && !summary && !dropped) return null;
  return {state: {cards: merged, review_notes: {summary}}, fromOrphans, fromLegacy, dropped,
          notes: Object.values(merged).filter((c) => c.note).length, summary: !!summary};
}

/**
 * Whether rsCarryAtBoot's result is written under the page key: only when it carried a card or a summary.
 * A carry that only left verdicts out writes nothing, so the key stays empty and a rebuild with the missing
 * verdict_aliases entry (same cards and bind, so the same key) still carries them (PR 243 review 2).
 * @param {object|null} c - rsCarryAtBoot's result.
 * @returns {boolean}
 */
function rsCarryWrites(c) {
  return !!c && (Object.keys(c.state.cards).length > 0 || !!c.state.review_notes.summary);
}

/**
 * The card an arrow key (or Previous / Next card) moves the zoom view to: one step over the shown
 * cards in page order (the open card counts even if hidden), held at the first and last.
 * @param {string[]} order
 * @param {Set<string>} hidden
 * @param {string} id - The zoom view's card.
 * @param {number} step - -1 or +1.
 * @returns {{id: string, held: boolean}} held is true at an end (id unchanged).
 */
function rsStepCard(order, hidden, id, step) {
  const vis = order.filter((x) => x === id || !hidden.has(x));
  const i = vis.indexOf(id);
  const j = Math.min(Math.max(i + step, 0), vis.length - 1);
  return {id: vis[j], held: j === i};
}

/**
 * The zoom view's image for a card or photo: the marks-free zoom_img_clean while marks are off (when
 * there is one), else zoom_img (sharper, larger), else the card image.
 * @param {{img: string, zoom_img?: string, zoom_img_clean?: string}} shown
 * @param {boolean} marksOn
 * @returns {string}
 */
function rsZoomSrc(shown, marksOn) {
  if (!marksOn && shown.zoom_img_clean) return shown.zoom_img_clean;
  return shown.zoom_img || shown.img;
}

// ---------------------------------------------------------------------------------------
// Timing (#276): how long each card was worked on, kept apart from the verdicts.
//
// Its own storage key, reviewsheet-time:<sheet>:<items_sha>, outside the state prefix (so rsOrphans never
// offers it as earlier work), and never read or written by the verdict paths: rsApply, rsQueue, rsUndo*,
// rsCarryOver and rsCommit do not know it exists, so undo, a re-rate or a clear cannot reach it, and the
// verdict key's saved_at and carry-over are unaffected. Value:
//   {bind_sha, cards: {id: {first_shown_at, first_rated_at, active_ms, views}},
//    sittings: [{start, end, active_ms, carried?}]}
// Times are ISO UTC. A save merges with what is stored (rsTimeMerge), so two tabs and a reload lose nothing.
// ---------------------------------------------------------------------------------------

/** Active time stops this long after the last input (a key, a click, a pointer move, a wheel or a scroll). */
const RS_IDLE_MS = 60000;
/** Credited time more than this far apart, in wall time, starts a new sitting. */
const RS_SITTING_GAP_MS = 30 * 60000;
/** While the page is open, timing is saved this often if it changed. */
const RS_TIME_TICK_MS = 15000;

/**
 * @param {string} sheet
 * @param {string} itemsSha
 * @returns {string} The timing key: outside `reviewsheet:<sheet>:`, so it is never an orphan.
 */
function rsTimeKey(sheet, itemsSha) {
  return `reviewsheet-time:${sheet}:${itemsSha}`;
}

const rsTimeIso = (ms) => new Date(ms).toISOString();
const rsTimeMin = (a, b) => (typeof a !== 'string' ? (typeof b === 'string' ? b : null)
                             : typeof b !== 'string' ? a : (b < a ? b : a));
const rsTimeNum = (v) => (Number.isFinite(v) && v > 0 ? v : 0);

/**
 * Reads a stored timing value; anything unreadable is null (and is replaced by the next save).
 * @param {string|null} raw
 * @returns {object|null}
 */
function rsTimeParse(raw) {
  let v;
  try {
    v = JSON.parse(raw);
  } catch (e) {
    return null;
  }
  if (!rsIsObject(v)) return null;
  return rsTimeMerge(v, null);
}

/**
 * Merges two timing values, card by card: the earlier first_shown_at and first_rated_at, the larger
 * active_ms and views; sittings matched by start, keeping the later end and the larger active_ms (a sitting
 * is carried only if every copy of it is). Idempotent and commutative, so it can be applied on every save,
 * in any order, by any tab. Either argument may be null.
 * @param {object|null} a
 * @param {object|null} b
 * @returns {{bind_sha: string|null, cards: object, sittings: object[]}}
 * @example rsTimeMerge({cards: {c: {active_ms: 5, views: 1}}}, {cards: {c: {active_ms: 9, views: 1}}}).cards.c.active_ms
 * // 9
 */
function rsTimeMerge(a, b) {
  const vals = [a, b].filter(rsIsObject);
  const binds = vals.map((v) => v.bind_sha).filter((s) => typeof s === 'string').sort();
  const cards = {};
  const ids = new Set();
  for (const v of vals) for (const id of Object.keys(rsIsObject(v.cards) ? v.cards : {})) ids.add(id);
  for (const id of [...ids].sort()) {
    let c = {first_shown_at: null, first_rated_at: null, active_ms: 0, views: 0};
    for (const v of vals) {
      const x = rsIsObject(v.cards) ? v.cards[id] : null;
      if (!rsIsObject(x)) continue;
      c = {first_shown_at: rsTimeMin(c.first_shown_at, x.first_shown_at),
           first_rated_at: rsTimeMin(c.first_rated_at, x.first_rated_at),
           active_ms: Math.max(c.active_ms, rsTimeNum(x.active_ms)), views: Math.max(c.views, rsTimeNum(x.views))};
    }
    cards[id] = c;
  }
  const byStart = new Map();
  for (const v of vals) {
    for (const s of Array.isArray(v.sittings) ? v.sittings : []) {
      if (!rsIsObject(s) || typeof s.start !== 'string') continue;
      const end = typeof s.end === 'string' ? s.end : s.start;
      const got = byStart.get(s.start);
      byStart.set(s.start, got ? {start: s.start, end: got.end > end ? got.end : end,
                                   active_ms: Math.max(got.active_ms, rsTimeNum(s.active_ms)),
                                   carried: got.carried && s.carried === true}
                               : {start: s.start, end, active_ms: rsTimeNum(s.active_ms), carried: s.carried === true});
    }
  }
  const sittings = [...byStart.values()].sort((x, y) => (x.start < y.start ? -1 : x.start > y.start ? 1 : 0))
    .map((s) => (s.carried ? s : {start: s.start, end: s.end, active_ms: s.active_ms}));
  return {bind_sha: binds.length ? binds[0] : null, cards, sittings};
}

/**
 * Saves timing: reads what is stored under key, merges this tab's timing into it and writes the result.
 * It never throws and never touches another key: on any failure it returns {ok: false}, and the caller keeps
 * its timing in memory for the next try. No banner, no queue: timing never stands in a verdict's way.
 * @param {Storage|null} storage
 * @param {string} key - rsTimeKey(...).
 * @param {object} mem - This tab's timing.
 * @param {string|null} bindSha
 * @returns {{ok: boolean, value?: object}} value: what was written.
 */
function rsTimeSave(storage, key, mem, bindSha) {
  try {
    const stored = rsTimeParse(storage.getItem(key));
    const value = rsTimeMerge(stored, Object.assign({}, mem, {bind_sha: bindSha === undefined ? null : bindSha}));
    storage.setItem(key, JSON.stringify(value));
    return {ok: true, value};
  } catch (e) {
    return {ok: false};
  }
}

/**
 * One step of the active-time clock. Time between the last step and this one is credited when the page
 * was visible, and only up to RS_IDLE_MS after the last input: a page left open is not time worked. It is
 * measured on performance.now(), which does not jump with the wall clock. The credit goes to the card that
 * was current over the interval (null: the sitting only), and carries the wall time its last millisecond
 * maps to (the last input's wall time plus the active time since it), which is where rsSittingStep puts it.
 * @param {object|null} clock - The previous step's clock, null at boot.
 * @param {{perf: number, wall: number, visible: boolean, input?: boolean, current?: string|null}} ev
 *   current: the current card from this step on (undefined keeps it).
 * @returns {{clock: object, credit: {id: string|null, ms: number, at: number}}}
 * @example
 * let c = rsClockStep(null, {perf: 0, wall: 0, visible: true, input: true, current: 'a'}).clock;
 * rsClockStep(c, {perf: 90000, wall: 90000, visible: true}).credit   // {id: 'a', ms: 60000, at: 60000}
 */
function rsClockStep(clock, ev) {
  const c = clock || {perf: ev.perf, inputPerf: null, inputWall: null, visible: ev.visible, current: null};
  let ms = 0;
  let at = ev.wall;
  if (c.visible && c.inputPerf !== null) {
    const end = Math.min(ev.perf, c.inputPerf + RS_IDLE_MS);
    ms = Math.max(0, Math.round(end - Math.max(c.perf, c.inputPerf)));
    at = c.inputWall + Math.max(0, end - c.inputPerf);
  }
  const next = {perf: ev.perf, inputPerf: c.inputPerf, inputWall: c.inputWall, visible: !!ev.visible,
                current: ev.current === undefined ? c.current : ev.current};
  if (ev.input) {
    next.inputPerf = ev.perf;
    next.inputWall = ev.wall;
  }
  return {clock: next, credit: {id: c.current, ms, at}};
}

/**
 * Adds credited time to the sittings. A sitting is a run of active time on one page load: a new one starts at
 * the first credited time after the page loads (bootStart), and when credited time resumes more than
 * RS_SITTING_GAP_MS of wall time after the current sitting ended (wall time, because performance.now() can
 * stop while a laptop sleeps). Nothing is added for 0 ms, so a sitting with no active time is never written.
 * Only this load's own, uncarried sittings are extended.
 * @param {object[]} sittings
 * @param {number} bootStart - Wall time (ms) of this page load.
 * @param {number} at - Wall time (ms) the credited time ends (rsClockStep's credit.at).
 * @param {number} addMs
 * @returns {object[]} A new list (the input is unchanged).
 */
function rsSittingStep(sittings, bootStart, at, addMs) {
  if (!(addMs > 0)) return sittings;
  const boot = rsTimeIso(bootStart);
  let i = sittings.length - 1;
  while (i >= 0 && (sittings[i].carried || sittings[i].start < boot)) i--;
  const from = at - addMs;
  if (i < 0 || from - Date.parse(sittings[i].end) > RS_SITTING_GAP_MS) {
    return sittings.concat([{start: rsTimeIso(Math.max(from, bootStart)), end: rsTimeIso(at), active_ms: addMs}]);
  }
  const s = sittings[i];
  const out = sittings.slice();
  out[i] = {start: s.start, end: rsTimeIso(Math.max(at, Date.parse(s.end))), active_ms: s.active_ms + addMs};
  return out;
}

/**
 * Timing carried over from earlier versions of the page: the other timing keys' values for this sheet with
 * this page's bind_sha, cut to this page's cards and merged (rsTimeMerge: the earliest first times, the largest
 * active_ms and views, never a sum). Their sittings come over marked carried: true, so the export can leave
 * them out of this page's own total. Independent of which version's verdict won a card's carry-over.
 * @param {object[]} orphanTimes - Parsed timing values (rsTimeParse).
 * @param {string[]} cardIds - This page's card ids.
 * @param {string|null} bindSha - This page's; without one nothing is carried.
 * @returns {object|null} null when nothing was carried.
 */
function rsTimeCarry(orphanTimes, cardIds, bindSha) {
  if (typeof bindSha !== 'string' || !bindSha) return null;
  const keep = new Set(cardIds);
  let out = null;
  for (const t of orphanTimes) {
    if (!rsIsObject(t) || t.bind_sha !== bindSha) continue;
    const cards = {};
    for (const [id, c] of Object.entries(rsIsObject(t.cards) ? t.cards : {})) if (keep.has(id)) cards[id] = c;
    const sittings = (Array.isArray(t.sittings) ? t.sittings : []).map((s) => Object.assign({}, s, {carried: true}));
    out = rsTimeMerge(out, {bind_sha: bindSha, cards, sittings});
  }
  if (!out || (!Object.keys(out.cards).length && !out.sittings.length)) return null;
  return out;
}

/**
 * The timing a page starts from when nothing is stored under its own timing key: rsTimeCarry over the sheet's
 * other timing keys. It runs whether or not the verdict key exists (unlike verdict carry-over, which needs an
 * empty verdict key), only with carry-over on and a bind, and it only reads.
 * @param {Storage} storage
 * @param {{sheet: string, key: string, bindSha: string|null, carryOver: boolean, order: string[]}} o
 *   key: this page's timing key.
 * @returns {object|null} The carried timing, to write under key; null when the key holds a value already,
 *   or nothing was carried.
 */
function rsTimeCarryAtBoot(storage, o) {
  if (!o.carryOver || typeof o.bindSha !== 'string' || !o.bindSha) return null;
  if (storage.getItem(o.key) !== null) return null;
  const prefix = `reviewsheet-time:${o.sheet}:`;
  const found = [];
  for (let i = 0; i < storage.length; i++) {
    const k = storage.key(i);
    if (k && k.startsWith(prefix) && k !== o.key) found.push(k);
  }
  return rsTimeCarry(found.sort().map((k) => rsTimeParse(storage.getItem(k))), o.order, o.bindSha);
}

/**
 * The page's timing controller: the clock, the current card, the sittings and when to save. Everything the
 * page wires to events goes through it, so node can drive it with a fake clock. Saves (through o.save, which
 * the page binds to rsTimeSave) happen only when something changed: on a current-card change, when the tab is
 * hidden, on pagehide, on rated(), on flush() (before an export) and on tick() (every RS_TIME_TICK_MS). Every
 * call to o.save is wrapped: a throw is a failed save, never an error out of the timer.
 * This tab's timing starts from what the key held at boot (o.initial), and adds to it: a merge takes the larger
 * active_ms and views, so a reload continues the count, and two tabs open on one page at once keep the larger
 * of their two counts, not the sum.
 * @param {{perf: function(): number, wall: function(): number, isVisible: function(): boolean,
 *          save: function(object): {ok: boolean, value?: object}, initial?: object|null, unsaved?: boolean}} o
 *   initial: the timing stored at boot, or carried over; unsaved: initial is not in storage yet (a carry whose
 *   write failed), so the first save writes it.
 * @returns {{input: function(), current: function(string|null), rated: function(string, string), visibility: function(),
 *            pagehide: function(), tick: function(), flush: function(): object, mem: function(): object}}
 *   flush returns the timing as saved (merged with what was stored), or this tab's own if the save failed.
 */
function rsTimer(o) {
  const bootStart = o.wall();
  let mem = rsTimeMerge(o.initial || null, null);
  let changed = !!o.unsaved;
  let clock = rsClockStep(null, {perf: o.perf(), wall: bootStart, visible: o.isVisible(), input: true}).clock;
  let lastSaved = null;
  const card = (id) => mem.cards[id] || {first_shown_at: null, first_rated_at: null, active_ms: 0, views: 0};
  function step(ev) {
    const r = rsClockStep(clock, Object.assign({perf: o.perf(), wall: o.wall(), visible: o.isVisible()}, ev));
    clock = r.clock;
    if (r.credit.ms > 0) {
      const cards = Object.assign({}, mem.cards);
      if (r.credit.id != null) {
        const c = card(r.credit.id);
        cards[r.credit.id] = Object.assign({}, c, {active_ms: c.active_ms + r.credit.ms});
      }
      mem = {bind_sha: mem.bind_sha, cards, sittings: rsSittingStep(mem.sittings, bootStart, r.credit.at, r.credit.ms)};
      changed = true;
    }
  }
  function save() {
    if (!changed) return lastSaved || mem;
    let r;
    try {
      r = o.save(mem);
    } catch (e) {
      r = {ok: false};
    }
    if (r && r.ok) {
      changed = false;
      lastSaved = r.value || mem;
      return lastSaved;
    }
    return mem;
  }
  return {
    input() { step({input: true}); },
    current(id) {
      const now = id == null ? null : id;
      if (now === clock.current) return;
      step({current: now});
      if (now != null) {
        const c = card(now);
        const cards = Object.assign({}, mem.cards);
        cards[now] = Object.assign({}, c, {first_shown_at: c.first_shown_at || rsTimeIso(o.wall()), views: c.views + 1});
        mem = Object.assign({}, mem, {cards});
        changed = true;
      }
      save();
    },
    rated(id, at) {
      step({});
      const c = card(id);
      if (!c.first_rated_at || (typeof at === 'string' && at < c.first_rated_at)) {
        const cards = Object.assign({}, mem.cards);
        cards[id] = Object.assign({}, c, {first_rated_at: typeof at === 'string' ? at : rsTimeIso(o.wall())});
        mem = Object.assign({}, mem, {cards});
        changed = true;
      }
      save();
    },
    visibility() {
      step({});
      if (!o.isVisible()) save();
    },
    pagehide() { step({}); save(); },
    tick() { step({}); save(); },
    flush() { step({}); return save(); },
    mem() { return mem; },
  };
}

/**
 * The export's `timing` map, from the timing as saved (rsTimer's flush): this page's cards only, in page order,
 * the sittings, the totals and the local time zone. active_ms_total sums this page's own sittings;
 * active_ms_total_with_carried adds those carried from earlier versions.
 * @param {object} t
 * @param {string[]} order
 * @param {number} tzOffsetMin - Minutes east of UTC (-new Date().getTimezoneOffset()).
 * @returns {object}
 */
function rsTimingExport(t, order, tzOffsetMin) {
  const m = rsTimeMerge(t, null);
  const cards = {};
  for (const id of order) if (m.cards[id]) cards[id] = Object.assign({}, m.cards[id]);
  const own = m.sittings.filter((s) => !s.carried).reduce((n, s) => n + s.active_ms, 0);
  const all = m.sittings.reduce((n, s) => n + s.active_ms, 0);
  return {cards, sittings: m.sittings.map((s) => Object.assign({}, s)), active_ms_total: own,
          active_ms_total_with_carried: all,
          cards_rated: Object.values(cards).filter((c) => typeof c.first_rated_at === 'string').length,
          tz_offset_min: tzOffsetMin};
}

/**
 * Runs a verdict change, then its timing: the verdict is committed and announced first, and the timing step
 * runs after it, inside a try, so a timing failure (a throw included) can never stop or delay a verdict.
 * @param {function(): *} verdict
 * @param {function(): *} timing
 * @returns {*} What verdict returned.
 */
function rsVerdictThenTiming(verdict, timing) {
  const r = verdict();
  try {
    timing();
  } catch (e) { /* timing is never allowed to cost a verdict */ }
  return r;
}

// ---------------------------------------------------------------------------------------
// DOM glue. Elements are found by getElementById and read through dataset only; no
// selector is ever built from a card id (ids may hold ':' and '.').
// ---------------------------------------------------------------------------------------

/** @returns {Storage|null} localStorage when the browser allows it. */
function rsLocalStorage() {
  try {
    const s = window.localStorage;
    s.getItem('reviewsheet-prefs');
    return s;
  } catch (e) {
    return null;
  }
}

let rsPannellumPromise = null;

/** Loads Pannellum's CSS and script once. @returns {Promise<void>} */
function rsLoadPannellum() {
  if (window.pannellum) return Promise.resolve();
  if (!rsPannellumPromise) {
    rsPannellumPromise = new Promise((resolve, reject) => {
      const css = document.createElement('link');
      css.rel = 'stylesheet';
      css.href = RS_PANNELLUM + '.css';
      css.integrity = RS_PANNELLUM_SRI.css;
      css.crossOrigin = 'anonymous';
      document.head.appendChild(css);
      const sc = document.createElement('script');
      sc.src = RS_PANNELLUM + '.js';
      sc.integrity = RS_PANNELLUM_SRI.js;
      sc.crossOrigin = 'anonymous';
      sc.onload = () => (window.pannellum ? resolve() : reject(new Error('the look-around library did not start')));
      sc.onerror = () => {
        rsPannellumPromise = null;
        reject(new Error('the look-around library could not load (offline, or it failed its integrity check)'));
      };
      document.head.appendChild(sc);
    });
  }
  return rsPannellumPromise;
}

/**
 * Loads pano/<id>.js, which sets window.PANO[id] to a data: URI (a page opened from disk
 * cannot hand a file: image to WebGL). @returns {Promise<string>}
 */
function rsLoadPano(dir, id) {
  return new Promise((resolve, reject) => {
    const take = () => {
      const src = window.PANO && window.PANO[id];
      if (!src) return false;
      delete window.PANO[id];   // the viewer keeps its own copy; don't hold every pano in memory
      resolve(src);
      return true;
    };
    if (take()) return;
    const sc = document.createElement('script');
    sc.src = `${dir}/${encodeURIComponent(id)}.js`;
    sc.onload = () => {
      sc.remove();
      if (!take()) reject(new Error(`the panorama file for ${id} is empty`));
    };
    sc.onerror = () => {
      sc.remove();
      reject(new Error(`the panorama file ${dir}/${id}.js is missing (run fetch)`));
    };
    document.head.appendChild(sc);
  });
}

/**
 * Wires a built page. Called once, from the page.
 * @param {{sheet: string, itemsSha: string, exportLabel: string|null, question: string,
 *          verdicts: Array<[string, string]>, panoDir: string, views?: boolean, marks?: boolean,
 *          clean?: boolean, lookOnDemand?: boolean, exportMeta?: object, bindSha?: string|null,
 *          carryOver?: boolean, legacyImport?: {key: string, shape: string},
 *          cards: Array<{id: string, label: string, img?: string, alt: string, notice?: string,
 *                        caption?: string, zoom_img?: string, zoom_img_clean?: string,
 *                        pano_id?: string, yaw?: number, pitch?: number,
 *                        views?: Array<{img: string, alt: string, caption: string, pano_id?: string,
 *                                       yaw?: number, pitch?: number, pins: object[]}>}>}} cfg
 */
function rsMount(cfg) {
  const $ = (id) => document.getElementById(id);
  // A data: URI image is in the page once, in its <img>, not repeated in the config: read it back.
  for (const c of cfg.cards) {
    if (c.img == null) c.img = document.getElementById('img-' + c.id).getAttribute('src');
    (c.views || []).forEach((v, i) => {
      if (v.img == null) v.img = document.getElementById(rsViewDomId('img-', c.id, i + 1)).getAttribute('src');
    });
  }
  const order = cfg.cards.map((c) => c.id);
  const byId = new Map(cfg.cards.map((c) => [c.id, c]));
  const labels = Object.fromEntries(cfg.verdicts);
  const key = rsStateKey(cfg.sheet, cfg.itemsSha);
  const ls = rsLocalStorage();
  const now = () => new Date().toISOString();
  const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const dialog = $('rs-zoom');
  const viewerEl = $('rs-viewer');
  const zimg = $('rs-zoom-img');

  const aliases = cfg.verdictAliases || {};
  const bindSha = cfg.bindSha === undefined ? null : cfg.bindSha;
  const boot = rsBootstrap(ls, key, now(), aliases);
  let state = boot.state;
  // Nothing stored under this page's key yet: carry verdicts over from earlier versions of the page
  // (same sheet and bind) and from a legacy page, then write this key once. Other keys are only read.
  // A failed write keeps the carried state in memory and takes the save-failed path, so the next
  // successful save (rsUpdate, which replays onto it while the key is still empty) stores it.
  let carriedMsg = '';
  let carriedN = 0;             // verdicts carried over
  let carryFailed = false;      // rsCarryAtBoot threw: the page starts empty, the earlier work is untouched
  let carryUnsaved = false;     // carried, but writing this page's key failed
  // Verdict-input lockout (rsVerdictInputIgnored): restarted each time a card is shown.
  const lockMs = Number.isFinite(cfg.inputLockMs) && cfg.inputLockMs >= 0 ? cfg.inputLockMs : RS_INPUT_LOCK_MS;
  let lockedUntil = -Infinity;
  let lockOnLoad = false;       // the zoom view's image for a newly shown card has not loaded yet
  const verdictButtons = [...document.querySelectorAll('button[data-verdict]')];
  let lockTimer = null;
  let lockShown = false;
  /** The lockout cue (rsLockView): every verdict button reads as unavailable while a press would be dropped. The
   * buttons are written only when the cue turns on or off, not on every card shown inside a lockout. */
  function paintLock() {
    const v = rsLockView(performance.now(), lockedUntil);
    if (v.locked !== lockShown) {
      lockShown = v.locked;
      for (const b of verdictButtons) {
        b.classList.toggle('rs-locked', v.locked);
        if (v.locked) b.setAttribute('aria-disabled', 'true');
        else b.removeAttribute('aria-disabled');
      }
    }
    clearTimeout(lockTimer);
    if (v.locked) lockTimer = setTimeout(paintLock, v.remainingMs + 1);
  }
  function lockInput() {
    lockedUntil = performance.now() + lockMs;
    paintLock();
  }
  /** Whether to ignore this verdict input; a locked one is dropped silently. */
  function verdictLocked(repeat) {
    return rsVerdictInputIgnored(performance.now(), lockedUntil, repeat);
  }
  if (boot.fresh && boot.writable && (cfg.carryOver || cfg.legacyImport)) {
    let c = null;
    try {
      c = rsCarryAtBoot(ls, {sheet: cfg.sheet, key, bindSha, carryOver: !!cfg.carryOver,
                             legacy: cfg.legacyImport || null, aliases, order,
                             verdicts: cfg.verdicts.map((v) => v[0])});
    } catch (e) {
      carryFailed = true;
    }
    if (c) {
      carriedMsg = rsCarryMessage(c);           // shown even when nothing was carried (only left out)
      carriedN = c.fromOrphans + c.fromLegacy;
      if (rsCarryWrites(c)) {
        const first = Object.assign({}, c.state, {bind_sha: bindSha, saved_at: now()});
        state = first;
        try {
          ls.setItem(key, JSON.stringify(first));
        } catch (e) {
          carryUnsaved = true;
        }
      }
    }
  }
  let saveFailed = !boot.writable || carryUnsaved;
  let pending = [];      // absolute actions not yet in storage (rsResolve, rsQueue)
  let dirty = carryUnsaved;     // so closing the tab warns while the carried work is only in memory
  let active = null;
  let zoomId = null;
  let hideOn = false;
  let hidden = new Set();
  let viewer = null;
  let gen = 0;
  let zoomK = 1;          // the photo shown in the zoom view, on a card with views
  const markbox = $('rs-zoom-markbox');

  // Timing (rsTimer): its own key, saved apart from the verdicts. It starts from what its key holds, or, when
  // that is empty, from earlier versions' timing with this bind (whether or not the verdict key exists). Every
  // call into it goes through time(), which swallows a failure: timing never costs the page a verdict, a
  // banner, a leave warning or an announcement.
  const timeKey = rsTimeKey(cfg.sheet, cfg.itemsSha);
  let timer = null;
  try {
    let initial = null;
    let unsaved = false;
    if (ls) {
      initial = rsTimeParse(ls.getItem(timeKey));
      const carried = initial ? null : rsTimeCarryAtBoot(ls, {sheet: cfg.sheet, key: timeKey, bindSha,
                                                              carryOver: !!cfg.carryOver, order});
      if (carried) {
        initial = carried;
        unsaved = !rsTimeSave(ls, timeKey, carried, bindSha).ok;
      }
    }
    timer = rsTimer({perf: () => performance.now(), wall: () => Date.now(),
                     isVisible: () => document.visibilityState !== 'hidden',
                     save: (mem) => (ls ? rsTimeSave(ls, timeKey, mem, bindSha) : {ok: false}), initial, unsaved});
  } catch (e) {
    timer = null;
  }
  function time(f) {
    try {
      if (timer) return f(timer);
    } catch (e) { /* timing is never allowed to cost the page anything */ }
    return null;
  }
  // Capture phase on window, because Pannellum swallows bubbling events; registered before the key handler
  // below, so a key's input step is taken before the verdict it may set.
  for (const type of ['keydown', 'pointerdown', 'pointermove', 'wheel', 'scroll']) {
    window.addEventListener(type, () => time((t) => t.input()), {capture: true, passive: true});
  }
  document.addEventListener('visibilitychange', () => time((t) => t.visibility()));
  window.addEventListener('pagehide', () => time((t) => t.pagehide()));
  setInterval(() => time((t) => t.tick()), RS_TIME_TICK_MS);
  /** The card the rater is on: the zoom view's card, else the grid card holding focus (if shown), else null.
   *  The zoom view's card stays current until its close steps run: the focus the browser gives the card that
   *  opened the view, as it shuts, is not the rater's. */
  function currentCard() {
    if (zoomId != null) return zoomId;
    const ae = document.activeElement;
    const el = ae && ae.closest ? ae.closest('.rs-card') : null;
    return el && !el.hidden ? el.dataset.id : null;
  }
  /** Tells the timing which card is current. */
  function timeCurrent() {
    const id = currentCard();
    time((t) => t.current(id));
  }
  window.addEventListener('focusin', timeCurrent, true);

  // Verdict undo (Undo button, Ctrl+Z): kept in this browser beside the state, under its own key.
  const undoKey = rsUndoKey(cfg.sheet, cfg.itemsSha);
  let undo = [];
  try { undo = rsUndoLoad(ls && ls.getItem(undoKey)); } catch (e) { /* empty */ }
  function paintUndo() {
    $('rs-undo').disabled = !undo.length;
  }
  function saveUndo() {
    try { ls && ls.setItem(undoKey, JSON.stringify(undo)); } catch (e) { /* this tab still undoes */ }
    paintUndo();
  }
  /** After a verdict change to id: remember the card as it was (before), if the verdict changed. */
  function recordUndo(id, before) {
    const next = rsUndoPush(undo, id, before, state.cards[id]);
    if (next !== undo) {
      undo = next;
      saveUndo();
    }
  }

  // The reference section starts open, but folded away once there is saved work: the rater has
  // seen it, and the cards should come first.
  const refBox = document.querySelector('details.rs-reference');
  if (refBox && Object.values(state.cards).some((c) => c.verdict)) refBox.open = false;

  let prefs = {shortcuts: true};
  try {
    const p = JSON.parse(ls && ls.getItem('reviewsheet-prefs'));
    if (rsIsObject(p) && typeof p.shortcuts === 'boolean') prefs = p;
  } catch (e) { /* defaults */ }

  // Messages in the same tick are joined, so a rating and the next card are both spoken (R9).
  let announceQueue = null;
  function announce(msg) {
    if (announceQueue) {
      announceQueue.push(msg);
      return;
    }
    announceQueue = [msg];
    queueMicrotask(() => {
      $(dialog.open ? 'rs-zoom-live' : 'rs-live').textContent = announceQueue.join(' ');
      announceQueue = null;
    });
  }

  function banner(msg, isError) {
    const b = $('rs-banner');
    b.textContent = msg;
    b.hidden = false;
    b.classList.toggle('rs-error', !!isError);
    b.setAttribute('role', isError ? 'alert' : 'status');
  }

  const BLOCKED = 'Ratings in this tab are not saved in this browser: export before you close it.';
  if (boot.error === 'unavailable') banner('This browser is not letting the page store anything. ' + BLOCKED, true);
  else if (boot.error === 'backup-failed') {
    banner('Stored work for this sheet could not be read, and no backup copy could be made, so the page ' +
           'will not write over it. ' + BLOCKED, true);
  } else if (boot.error === 'save-failed') banner(`Unreadable stored work was kept as ${boot.backupKey}, but saving failed. ` + BLOCKED, true);
  else if (boot.backupKey) {
    banner(`Stored work for this sheet could not be read. It was kept unchanged as ${boot.backupKey} ` +
           '(download it below), and this sheet started empty.', false);
  } else if (carryUnsaved) {
    banner(`${carriedMsg} Saving it failed (storage full or blocked). ` + BLOCKED, true);
  } else if (carryFailed) {
    banner('Carrying verdicts over from an earlier version of this page failed, so this page started empty. ' +
           'The earlier work is untouched: download it from the earlier-work notice below.', true);
  } else if (carriedMsg) {
    // A remembered Hide decided hides every carried card at once: say so, or they look lost (PR 243 review).
    let hides = false;
    try { hides = carriedN > 0 && JSON.parse(ls.getItem(rsUiKey(cfg.sheet))).hideDecided === true; } catch (e) { /* no */ }
    const msg = carriedMsg + (hides ? ' Hide decided is on, so those cards are hidden: untick it to see them.' : '');
    banner(msg, false);
    announce(msg);
  }

  function failSave() {
    if (!saveFailed) {
      saveFailed = true;
      banner('Saving failed (storage full or blocked). ' + BLOCKED, true);
    }
  }

  function saveRecovered() {
    if (saveFailed && boot.writable) {
      saveFailed = false;
      banner('Saving works again: every rating in this tab is now stored in this browser.', false);
    }
  }

  const adjKey = `reviewsheet-adjust:${cfg.sheet}`;
  const adjStore = ls && {getItem: () => ls.getItem(adjKey), setItem: (k, v) => ls.setItem(adjKey, v)};
  const viewImgs = [];
  for (const c of cfg.cards) {
    for (let k = 2; c.views && k <= c.views.length; k++) viewImgs.push($(rsViewDomId('img-', c.id, k)));
  }
  const adjust = new PanoImageAdjustments([viewerEl, zimg, ...order.map((id) => $('img-' + id)), ...viewImgs], adjStore);
  const adjStamp = () => (adjust.isDefault() ? null : adjust.values());

  function commit(action, msg) {
    const m = rsCommit({state, pending, writable: boot.writable, saveFailed: saveFailed && boot.writable, aliases, bindSha},
                       action, ls, key, now());
    state = m.state;
    pending = m.pending;
    if (m.failedNow) failSave();
    if (m.recovered) saveRecovered();
    dirty = true;
    if (action.id) paintCard(action.id);
    paintZoom();
    paintHeader();
    if (msg) announce(msg);
  }

  function setValue(el, v) {
    if (document.activeElement !== el && el.value !== v) el.value = v;   // never repaint a focused field
  }

  function paintButtons(container, view) {
    for (const b of container.querySelectorAll('button[data-verdict]')) {
      b.setAttribute('aria-pressed', String(view.pressed[b.dataset.verdict]));
    }
  }

  function paintCard(id) {
    const card = byId.get(id);
    const v = rsView(state, card, 'card', cfg);
    const el = $('card-' + id);
    el.classList.toggle('rs-done', v.done);
    el.hidden = hidden.has(id);
    paintButtons(el, v);
    $('state-' + id).textContent = v.stateText;
    setValue($('note-' + id), v.note);
  }

  function paintZoom() {
    if (zoomId == null) return;
    const card = byId.get(zoomId);
    const v = rsView(state, card, 'zoom', cfg);
    $('rs-zoom-title').textContent = card.views && card.views.length > 1 ? `${v.title}, photo ${zoomK} of ${card.views.length}` : v.title;
    $('rs-zoom-legend').textContent = v.legend;
    $('rs-zoom-notice').textContent = v.notice;
    $('rs-zoom-notice').hidden = !v.notice;
    $('rs-zoom-state').textContent = v.stateText;
    paintButtons($('rs-zoom-verdicts'), v);
    setValue($('rs-zoom-note'), v.note);
  }

  function paintHeader() {
    const n = order.filter((id) => rsDecided(state, id)).length;
    $('rs-back').disabled = rsBack(state, order, null) == null;
    $('rs-count').textContent = String(n);
    $('rs-dirty').hidden = !dirty;
    $('rs-alldone').hidden = n < order.length;
    setValue($('rs-summary'), state.review_notes.summary || '');
  }

  function paintAll() {
    order.forEach(paintCard);
    paintZoom();
    paintHeader();
  }

  function setActive(id) {
    if (active != null) $('card-' + active).classList.remove('rs-active');
    active = id;
    if (id != null) $('card-' + id).classList.add('rs-active');
  }

  // A decided card held shown with Hide decided on (Back went to it, or another tab decided it while the rater was
  // on it), until the rater moves on.
  let heldId = null;
  /** Hides every decided card (with Hide decided on) but keep, if given, which stays shown until the rater moves on. */
  function hidePass(keep) {
    heldId = keep != null && rsDecided(state, keep) ? keep : null;
    hidden = new Set(rsBackHidden(state, order, hideOn, heldId));
    order.forEach((id) => { $('card-' + id).hidden = hidden.has(id); });
    if (active != null && hidden.has(active)) setActive(null);
  }

  function focusCard(id) {
    setActive(id);
    lockInput();
    const btn = $('open-' + id);
    btn.focus({preventScroll: true});
    btn.scrollIntoView({block: 'center', behavior: reduceMotion ? 'auto' : 'smooth'});
  }

  function allDone() {
    paintHeader();
    announce(`All ${order.length} cards are decided. Export your verdicts.`);
    $('rs-export').focus();
  }

  /**
   * Next undecided, as a pass boundary: hide pass first, then move. In the zoom view (a digit, a verdict
   * click, n or the button) it opens the next undecided card; with none left it stays on this card and
   * says so, and closing then goes to Export. keepFocus: the move came from a zoom-view control.
   */
  function advance(fromId, keepFocus) {
    const nx = rsNextUndecided(order, state, fromId);
    hidePass();
    if (dialog.open) {
      if (nx != null && nx !== zoomId) openZoom(nx, 1, keepFocus);
      else if (nx == null) {
        closeToExport = true;
        paintHeader();
        announce(`Last card: all ${order.length} cards are decided. Export your verdicts.`);
      } else announce('Last card: no other card is undecided.');
    } else if (nx != null) focusCard(nx);
    else allDone();
  }

  function rate(id, verdict, toggle) {
    // The verdict is committed and announced first; its timing (first_rated_at) after, and only for a verdict.
    rsVerdictThenTiming(() => {
      const before = state.cards[id];
      commit({type: 'rate', id, verdict, toggle, adjust: adjStamp()});
      recordUndo(id, before);
      const v = state.cards[id].verdict;
      announce(`${byId.get(id).label}: ${v ? labels[v] : 'verdict cleared'}`);
    }, () => {
      const c = state.cards[id];
      if (c && c.verdict) time((t) => t.rated(id, c.rated_at));
    });
  }

  /** Another card is now current: the held card goes back under the hide pass. */
  function leaveHeld(id) {
    if (heldId == null || id === heldId) return;
    const was = heldId;
    heldId = null;
    if (hideOn && rsDecided(state, was)) {
      hidden.add(was);
      $('card-' + was).hidden = true;
    }
  }
  /** Goes to the last rated card before the current one (rsBack): shown, focused, or opened in the zoom view. */
  function doBack() {
    const id = rsBack(state, order, dialog.open ? zoomId : active);
    if (id == null) {
      announce('No earlier rated card.');
      return;
    }
    hidePass(id);
    announce(`Back to ${byId.get(id).label}: ${rsView(state, byId.get(id), 'card', cfg).stateText}.`);
    if (dialog.open) openZoom(id);
    else focusCard(id);
  }

  /** Undoes the last verdict change: the card gets its verdict back, is shown again and takes focus. */
  function doUndo() {
    const r = rsUndoPop(undo);
    if (!r.entry) {
      announce('Nothing to undo.');
      return;
    }
    undo = r.stack;
    saveUndo();
    const id = r.entry.id;
    if (!byId.has(id)) return;
    hidden.delete(id);          // shown until the next hide pass
    commit(rsUndoAction(r.entry));
    const v = state.cards[id] && state.cards[id].verdict;
    announce(`Undone. ${byId.get(id).label}: ${v ? `back to ${labels[v] || v}` : 'back to undecided'}.`);
    if (dialog.open) {
      if (zoomId !== id) openZoom(id);
    } else focusCard(id);
  }

  // ---- cards ----
  for (const id of order) {
    const el = $('card-' + id);
    el.addEventListener('focusin', () => {
      if (zoomId != null) return;   // the zoom view is shutting: see currentCard
      leaveHeld(id);
      setActive(id);
    });
    // A click that leaves focus outside the card (its heading, or Safari, which does not focus a
    // clicked button) focuses the card itself, so number keys act on the card that was clicked.
    el.addEventListener('click', () => {
      if (!dialog.open && !el.contains(document.activeElement)) el.focus({preventScroll: true});
    });
    const card = byId.get(id);
    if (card.views) {
      card.views.forEach((v, i) => {
        const k = i + 1;
        const btn = $(rsViewDomId('open-', id, k));
        btn.addEventListener('click', () => openZoom(id, k));
        for (const [ev, on] of [['pointerenter', true], ['pointerleave', false], ['focus', true], ['blur', false]]) {
          btn.addEventListener(ev, () => highlight(el, k, on));
        }
      });
    } else {
      $('open-' + id).addEventListener('click', () => openZoom(id));
    }
    for (const b of el.querySelectorAll('button[data-verdict]')) {
      b.addEventListener('click', () => {
        if (verdictLocked(false)) return;
        rate(id, b.dataset.verdict, true);   // focus stays on the button...
        if (rsClickHides(state, id, hideOn)) advance(id);   // ...unless the card hides: then the next undecided
      });
    }
    $('note-' + id).addEventListener('input', (e) => commit({type: 'note', id, text: e.target.value}));
  }

  // ---- header ----
  // Hide decided is remembered per sheet (rsUiKey); a sheet never seen starts with it off.
  const uiKey = rsUiKey(cfg.sheet);
  $('rs-hide').addEventListener('change', (e) => {
    hideOn = e.target.checked;
    try { ls && ls.setItem(uiKey, JSON.stringify({hideDecided: hideOn})); } catch (err) { /* not remembered */ }
    hidePass();
    announce(hideOn ? `${hidden.size} decided cards hidden.` : 'All cards shown.');
  });
  $('rs-next').addEventListener('click', () => advance(active));
  $('rs-undo').addEventListener('click', doUndo);
  $('rs-back').addEventListener('click', doBack);
  const keysBox = $('rs-keys');
  // Level grid over the look-around (cfg.levelGrid): on by default, remembered for all sheets.
  const gridBox = $('rs-levelgrid-toggle');
  if (cfg.levelGrid) {
    $('rs-levelgrid-wrap').hidden = false;
    gridBox.checked = prefs.levelGrid !== false;
    $('rs-levelgrid').hidden = !gridBox.checked;
    gridBox.addEventListener('change', () => {
      $('rs-levelgrid').hidden = !gridBox.checked;
      prefs = Object.assign({}, prefs, {levelGrid: gridBox.checked});
      try { ls && ls.setItem('reviewsheet-prefs', JSON.stringify(prefs)); } catch (e) { /* not remembered */ }
      announce(gridBox.checked ? 'Level grid lines on: the view is held level.'
                               : 'Level grid lines off: the view can tilt up and down.');
    });
  }
  keysBox.checked = prefs.shortcuts;
  // A browser may restore the box on reload (N15): the stored choice decides, not the browser.
  try {
    const ui = JSON.parse(ls && ls.getItem(uiKey));
    hideOn = rsIsObject(ui) && ui.hideDecided === true;
  } catch (e) { hideOn = false; }
  $('rs-hide').checked = hideOn;
  keysBox.addEventListener('change', () => {
    prefs = Object.assign({}, prefs, {shortcuts: keysBox.checked});
    try { ls && ls.setItem('reviewsheet-prefs', JSON.stringify(prefs)); } catch (e) { /* not remembered */ }
    announce(`Number-key shortcuts ${prefs.shortcuts ? 'on' : 'off'}.`);
  });
  $('rs-summary').addEventListener('input', (e) => commit({type: 'summary', text: e.target.value}));

  function download(obj, name) {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([JSON.stringify(obj, null, 1)], {type: 'application/json'}));
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  $('rs-export').addEventListener('click', () => {
    const timing = time((t) => rsTimingExport(t.flush(), order, -new Date().getTimezoneOffset()));
    const out = rsExport(state, {sheet: cfg.sheet, itemsSha: cfg.itemsSha, order,
                                 adjustments: adjust.values(), now: now(), verdictAliases: aliases,
                                 exportMeta: cfg.exportMeta, exportFields: cfg.exportFields, timing});
    const name = rsExportName(cfg.sheet, cfg.exportLabel, new Date());
    download(out, name);
    dirty = false;
    paintHeader();
    announce(`Exported ${Object.values(out.verdicts).filter(Boolean).length} decided cards as ${name}.`);
  });

  // ---- image adjustments: one model, two slider panels ----
  function paintAdjust() {
    const parts = [];
    for (const k of PanoImageAdjustments.KEYS) {
      const v = adjust.get(k);
      const text = k === 'shadows' ? String(v) : `${v}%`;
      for (const p of ['rs-adj-', 'rs-zadj-']) {
        setValue($(p + k), String(v));
        $(p + k + '-out').textContent = text;
      }
      if (v !== PanoImageAdjustments.SPECS[k].default) parts.push(`${k} ${text}`);
    }
    const words = parts.length ? `Adjusted: ${parts.join(', ')}.` : 'All at defaults.';
    $('rs-adj-state').textContent = words;
    $('rs-zadj-state').textContent = words;
  }
  for (const p of ['rs-adj-', 'rs-zadj-']) {
    for (const k of PanoImageAdjustments.KEYS) {
      const inp = $(p + k);
      const sp = PanoImageAdjustments.SPECS[k];
      Object.assign(inp, {min: sp.min, max: sp.max, step: sp.step});
      inp.addEventListener('input', () => adjust.set(k, Number(inp.value)));
    }
    $(p + 'reset').addEventListener('click', () => adjust.reset());
  }
  adjust.onChange(paintAdjust);

  // ---- several photos per card: highlight, marks ----
  /** Highlights photo k and every element with data-rs-view="k" inside root (a card or the zoom aside). */
  function highlight(root, k, on) {
    for (const e of root.querySelectorAll('[data-rs-view]')) {
      e.classList.toggle('rs-hl', on && e.dataset.rsView === String(k));
    }
    for (const li of root.querySelectorAll('li.rs-view')) li.classList.toggle('rs-hl', on && li.dataset.k === String(k));
  }

  let marksOn = true;
  function setMarks(on, say) {
    marksOn = on;
    document.body.classList.toggle('rs-nomarks', !on);
    $('rs-marks-toggle').checked = on;
    $('rs-zmarks-toggle').checked = on;
    // A photo with a marks-free variant (zoom_img_clean) swaps image in the zoom view (rsZoomSrc).
    if (zoomId != null) {
      const card = byId.get(zoomId);
      const shown = card.views ? card.views[zoomK - 1] : card;
      const src = rsZoomSrc(shown, on);
      if (zimg.getAttribute('src') !== src) zimg.src = src;
    }
    if (say) announce(on ? 'Marks shown.' : 'Marks hidden.');
  }
  if (cfg.marks || cfg.clean) {
    $('rs-marks-wrap').hidden = !cfg.marks;   // the grid box toggles overlay marks only
    $('rs-zmarks-wrap').hidden = false;
    $('rs-marks-toggle').addEventListener('change', (e) => setMarks(e.target.checked, true));
    $('rs-zmarks-toggle').addEventListener('change', (e) => setMarks(e.target.checked, true));
  }

  /** Puts the zoom view's marks exactly over the still image (which is drawn with object-fit: contain).
   *  Called after showModal, when the stage has its size (review 1 N10), and on the image's load. */
  function fitMarks() {
    if (markbox.hidden || !zimg.naturalWidth) return;
    const b = rsFitBox(zimg.clientWidth, zimg.clientHeight, zimg.naturalWidth, zimg.naturalHeight);
    Object.assign(markbox.style, {left: `${zimg.offsetLeft + b.left}px`, top: `${zimg.offsetTop + b.top}px`,
                                  width: `${b.width}px`, height: `${b.height}px`});
  }
  zimg.addEventListener('load', () => {
    afterClose();   // shut, but the browser's close event has not come: endZoom calls the lockout off
    fitMarks();
    // a newly shown card's image is up: the lockout starts again from here (#246 stage-2 rule)
    if (lockOnLoad) {
      lockOnLoad = false;
      lockInput();
    }
  });
  // a failed image never restarts the lockout later (#243 review 3, nit 2)
  zimg.addEventListener('error', () => { lockOnLoad = false; });
  window.addEventListener('resize', fitMarks);

  // ---- zoom view ----
  function status(msg) {
    $('rs-zoom-status').textContent = msg;
  }

  let lookedOff = null;     // removes the current card's looked-around listeners (G2)
  let closeToExport = false;
  let lookPhase = 'photo';  // 'photo', 'loading' or 'look' (rsLookStep)
  let openerId = null;      // the card and photo whose button opened the zoom view: focus returns there
  let openerK = 1;

  /** The Look around button's words, with its key named as a capital L (review 1 S8). */
  function lookLabel(words, withKey) {
    const b = $('rs-look');
    b.textContent = words;
    if (withKey) {
      const k = document.createElement('kbd');
      k.textContent = 'L';
      b.append(' ', k);
    }
  }

  /**
   * Focus inside the zoom view (rsZoomFocus). before: the element focused before openZoom changed the
   * buttons, read first so a step that disables or hides it is seen (review 2 N8).
   */
  function focusZoom(keepFocus, before) {
    const inZoom = before && before !== document.body && dialog.contains(before) && !viewerEl.contains(before);
    const active = inZoom ? (before.id || '(element)') : null;
    const gone = (el) => !el || el.disabled || !!el.closest('[hidden]');
    const unusable = new Set(['rs-view-prev', 'rs-view-next', 'rs-look'].filter((i) => gone($(i))));
    if (active && gone(before)) unusable.add(active);
    const t = rsZoomFocus({keep: !!keepFocus, active, unusable, lookOnDemand: !!cfg.lookOnDemand, looking: !!viewer});
    (t === active ? before : $(t)).focus();
  }

  function destroyViewer() {
    if (lookedOff) lookedOff();
    if (viewer) {
      try { viewer.destroy(); } catch (e) { /* already gone */ }
      viewer = null;
    }
  }

  /**
   * Opens the zoom view on a card, at photo k on a card with views (default 1). The look-around
   * starts at once, or on request (startLook) when the sheet loads it on demand. keepFocus: the
   * call came from a control inside the zoom view, which keeps focus (focusZoom).
   */
  function openZoom(id, k, keepFocus) {
    endZoom();      // reopened before the browser's close event: end that closing, without going to its card
    const before = document.activeElement;
    const card = byId.get(id);
    const switching = dialog.open;
    const sameCard = switching && zoomId === id;
    gen += 1;
    destroyViewer();
    lookPhase = 'photo';
    leaveHeld(id);
    zoomId = id;
    setActive(id);
    const views = card.views || null;
    zoomK = views ? Math.min(Math.max(k || 1, 1), views.length) : 1;
    if (!switching) {
      openerId = id;
      openerK = zoomK;
    }
    const shown = views ? views[zoomK - 1] : card;
    const several = !!views && views.length > 1;    // one photo gets no number and no step buttons
    if (!sameCard) {
      lockInput();
      lockOnLoad = true;
    }
    zimg.src = rsZoomSrc(shown, marksOn);
    zimg.alt = shown.alt;
    zimg.hidden = false;
    const aside = $('aside-' + id);
    const lay = rsZoomLayout({views: several, lookOnDemand: !!cfg.lookOnDemand, lookable: !!shown.pano_id,
                              aside: !!aside, caption: !!shown.caption});
    viewerEl.tabIndex = lay.viewerTab;
    $('rs-zoom-viewbar').hidden = !lay.viewbar;
    // A card with one photo shows its caption here too, unnumbered (rsZoomLayout's caption is a numbered photo's).
    $('rs-zoom-caption').hidden = !(lay.caption || (!several && shown.caption));
    $('rs-zoom-caption').textContent = several ? `Photo ${zoomK}: ${shown.caption}` : (shown.caption || '');
    markbox.textContent = '';
    if (views) {
      $('rs-view-pos').textContent = `Photo ${zoomK} of ${views.length}`;
      $('rs-view-prev').disabled = zoomK === 1;
      $('rs-view-next').disabled = zoomK === views.length;
      const svg = $(rsViewDomId('img-', id, zoomK)).parentNode.querySelector('svg.rs-marks');
      if (svg) markbox.appendChild(svg.cloneNode(true));
    }
    $('rs-zoom-aside').innerHTML = aside ? aside.innerHTML : '';
    $('rs-zoom-aside').hidden = !lay.aside;
    if (views) highlight($('rs-zoom-aside'), zoomK, true);
    markbox.hidden = !markbox.firstChild;
    const lookable = !!shown.pano_id;
    $('rs-look').hidden = !lay.look;
    lookLabel('Look around', true);
    $('rs-zoom-tools').hidden = !lay.tools;
    paintZoom();
    if (!dialog.open) dialog.showModal();
    fitMarks();
    focusZoom(keepFocus, before);
    timeCurrent();
    if (switching && !sameCard) announce(`Now ${card.label}: ${rsView(state, card, 'zoom', cfg).stateText}.`);
    else if (sameCard && several) announce(`Photo ${zoomK} of ${views.length}.`);
    if (!lookable) {
      status(views ? 'No look-around for this photo; the photo is all there is.'
                   : 'No look-around for this card; the image is all there is.');
      return;
    }
    if (cfg.lookOnDemand) {
      status('The photo, with its marks. Press L, or Look around, to turn around in the panorama it came from.');
      return;
    }
    startLook();
  }

  /** A look-around that failed: its viewer goes (Pannellum's error box would stay over the photo). */
  function lookFailed() {
    lookPhase = rsLookStep(lookPhase, 'failed').phase;
    destroyViewer();
    zimg.hidden = false;
    markbox.hidden = !markbox.firstChild;
    if (cfg.lookOnDemand) lookLabel('Look around', true);
  }

  /** Loads the look-around for the zoom view's card (or photo) into the stage. */
  function startLook() {
    const card = byId.get(zoomId);
    const shown = card.views ? card.views[zoomK - 1] : card;
    if (!shown.pano_id) return;
    gen += 1;
    const g = gen;
    const id = zoomId;
    destroyViewer();
    // The button stays where it is, so focus on it stays too (review 1 S6); a press while loading cancels.
    lookPhase = 'loading';
    if (cfg.lookOnDemand) lookLabel('Loading look-around…', false);
    status('Loading look-around…');
    Promise.all([rsLoadPannellum(), rsLoadPano(cfg.panoDir, shown.pano_id)]).then(([, src]) => {
      if (g !== gen || !dialog.open) return;
      viewer = window.pannellum.viewer(viewerEl, rsViewerConfig(shown, src, cfg.levelGrid, gridBox.checked));
      viewer.on('load', () => {
        if (g !== gen) return;
        zimg.hidden = true;
        markbox.hidden = true;
        lookPhase = rsLookStep(lookPhase, 'loaded').phase;
        viewerEl.tabIndex = 0;
        if (cfg.lookOnDemand) {
          lookLabel('Back to the photo', true);
          // Started by the key: focus goes to the view, where the arrow keys turn it. From the button: stays.
          const ae = document.activeElement;
          if (!ae || ae === document.body || ae === $('rs-zoom-title')) viewerEl.focus();
        }
        status('Look-around ready: drag, or use the arrow keys and plus/minus once the view has focus.' +
               (cfg.levelGrid ? ' While the grid lines are on, the view stays level: it turns left and right but ' +
                                'not up or down. Switch the lines off to look up or down.' : ''));
        // Hold the pitch at 0 while the grid is shown: every frame, until this card's view goes.
        const hold = () => {
          if (g !== gen || !viewer) return;
          const t = rsHeldPitch(cfg.levelGrid, gridBox.checked, viewer.getPitch());
          if (t !== null) viewer.setPitch(t, false);
          requestAnimationFrame(hold);
        };
        if (cfg.levelGrid) requestAnimationFrame(hold);
        // looked_around means the rater moved the view, not that it loaded (review N6).
        // Tab, Shift or a digit does not count (R4).
        const evs = ['pointerdown', 'keydown', 'wheel'];
        const looked = (e) => {
          if (e.type === 'keydown' && !rsIsLookKey(e.key)) return;
          lookedOff();
          if (g === gen) commit({type: 'looked', id});
        };
        lookedOff = () => {
          evs.forEach((t) => viewerEl.removeEventListener(t, looked, true));
          lookedOff = null;
        };
        evs.forEach((t) => viewerEl.addEventListener(t, looked, true));
      });
      viewer.on('error', (m) => {
        if (g !== gen) return;
        lookFailed();
        status(`Look-around failed (${m}); the image stays.`);
      });
    }).catch((err) => {
      if (g !== gen) return;
      lookFailed();
      status(`Look-around unavailable: ${err.message}. The image stays.`);
    });
  }

  for (const b of $('rs-zoom-verdicts').querySelectorAll('button[data-verdict]')) {
    b.addEventListener('click', () => {
      if (verdictLocked(false)) return;
      const id = zoomId;
      rate(id, b.dataset.verdict, true);
      // The grid card hides now (rsCloseFocus moves focus on when the zoom view closes).
      if (rsClickHides(state, id, hideOn)) {
        hidden.add(id);
        paintCard(id);
      }
      // A click that rated moves on to the next undecided card, as a digit does, with focus kept on the
      // verdict buttons; a click that cleared the verdict stays.
      if (rsDecided(state, id)) advance(id, true);
    });
  }
  $('rs-zoom-note').addEventListener('input', (e) => commit({type: 'note', id: zoomId, text: e.target.value}));
  $('rs-zoom-next').addEventListener('click', () => advance(zoomId));
  function stepView(step) {
    const card = zoomId != null && byId.get(zoomId);
    if (!card || !card.views) return;
    const k = rsStepView(zoomK, card.views.length, step);
    if (k !== zoomK) openZoom(zoomId, k, true);
  }
  $('rs-view-prev').addEventListener('click', () => stepView(-1));
  $('rs-view-next').addEventListener('click', () => stepView(1));
  /** Previous / next shown card in the zoom view (arrow keys and the two buttons), held at the ends. */
  function stepCard(step, keepFocus) {
    if (zoomId == null) return;
    const r = rsStepCard(order, hidden, zoomId, step);
    if (r.held) announce(step < 0 ? 'First card.' : 'Last card.');
    else openZoom(r.id, 1, keepFocus);
  }
  $('rs-card-prev').addEventListener('click', () => stepCard(-1, true));
  $('rs-card-next').addEventListener('click', () => stepCard(1, true));
  /** On a look-on-demand sheet, l (or the button) loads the look-around, and again goes back to the photo. */
  function toggleLook() {
    if (zoomId == null) return;
    const s = rsLookStep(lookPhase, 'press');
    if (s.act === 'start') startLook();
    else {
      openZoom(zoomId, zoomK, true);                  // back to the photo; a pending load is dropped (gen)
      if (s.act === 'cancel') status('Look-around cancelled; the photo stays. Press L to try again.');
    }
  }
  $('rs-look').addEventListener('click', toggleLook);
  /** Shuts the zoom view and runs the close steps at once. dialog.close() puts focus on the button that opened the
   *  view, and the browser's close event comes in a later task: a key pressed between the two would act on that card. */
  function closeZoom() {
    dialog.close();
    afterClose();
  }
  /** Ends the shut zoom view's own state, once per closing: the card it was on and whether to go to Export, or null
   *  when there is nothing to end. */
  function endZoom() {
    if (!rsCloseDue({open: dialog.open, zoomId})) return null;
    gen += 1;             // a look-around still loading is dropped
    lockOnLoad = false;   // an image that loads after the view closed must not lock the grid (#243 review 3)
    destroyViewer();
    const id = zoomId;
    zoomId = null;
    // Export only if every card is still decided now (an undo, clear or card step since may have changed it).
    const toExport = closeToExport && rsNextUndecided(order, state, id) == null;
    closeToExport = false;
    return {id, toExport};
  }
  /** The close steps: endZoom, then focus and the timing's current card. Also run on the close event, and before a
   *  key, for a close the browser makes itself. Returns whether they ran. */
  function afterClose() {
    const ended = endZoom();
    if (!ended) return false;
    const {id, toExport} = ended;
    const target = rsCloseFocus(id, toExport, state, order, hidden);
    if (target === 'open-' + id) {
      // Back to the photo whose button opened the zoom view, not always photo 1 (review 1 N4).
      const k = rsCloseView(id, openerId, openerK);
      ($(rsViewDomId('open-', id, k)) || $(target)).focus();
    } else if (target.startsWith('open-')) focusCard(target.slice(5));
    else $(target).focus();
    timeCurrent();        // no focus event comes when the browser had already put focus there
    return true;
  }
  $('rs-zoom-close').addEventListener('click', closeZoom);
  dialog.addEventListener('close', afterClose);

  // ---- keys: capture phase, so Esc closes even though Pannellum swallows it ----
  window.addEventListener('keydown', (e) => {
    // After a close the browser made itself, focus was still on the opener when this key was sent: use where it is now.
    const t = (afterClose() ? document.activeElement : e.target) || {};
    // A held Enter on a focused verdict button clicks it once per repeat, rating card after card (PR 243
    // review 2): a repeat never activates one. (Space clicks on keyup, once; swallowed here too.) Nor a card's photo:
    // an Enter held on the zoom view's Close button would open the view again. Nor Export: one file per repeat.
    if (e.repeat && (e.key === 'Enter' || e.key === ' ') && t.closest && t.closest('button[data-verdict], .rs-imgbtn, #rs-export')) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    const cardEl = t.closest ? t.closest('.rs-card') : null;
    const current = rsKeyTarget({zoomOpen: dialog.open, zoomId, focusCardId: cardEl ? cardEl.dataset.id : null,
                                 focusCardHidden: cardEl ? cardEl.hidden : false});
    const a = rsKeyAction({key: e.key, repeat: e.repeat, ctrlKey: e.ctrlKey, altKey: e.altKey, metaKey: e.metaKey,
                           shiftKey: e.shiftKey,
                           targetTag: t.tagName, targetType: t.type, targetEditable: t.isContentEditable},
                          {shortcuts: prefs.shortcuts, zoomOpen: dialog.open, current, verdicts: cfg.verdicts,
                           // a clean-only sheet's m acts in the zoom view only: the grid has nothing to swap
                           marks: !!(cfg.marks || (cfg.clean && dialog.open)), views: !!cfg.views, look: !!cfg.lookOnDemand,
                           cardStep: true, looking: !!viewer || lookPhase !== 'photo'});
    if (!a) return;
    e.preventDefault();
    e.stopPropagation();
    if ((a.type === 'rate' || a.type === 'clear') && verdictLocked(e.repeat)) return;
    if (a.type === 'close') closeZoom();
    else if (a.type === 'next') advance(dialog.open ? zoomId : active);
    else if (a.type === 'card') stepCard(a.step, false);
    else if (a.type === 'marks') setMarks(!marksOn, true);
    else if (a.type === 'view') stepView(a.step);
    else if (a.type === 'look') toggleLook();
    else if (a.type === 'open') openZoom(a.id);
    else if (a.type === 'undo') doUndo();
    else if (a.type === 'back') doBack();
    else if (a.type === 'clear') {
      const before = state.cards[a.id];
      commit({type: 'clear', id: a.id});
      recordUndo(a.id, before);
      announce(`${byId.get(a.id).label}: verdict cleared`);
    } else if (a.type === 'rate') {
      rate(a.id, a.verdict, false);
      advance(a.id);
    }
  }, true);

  // ---- other tabs, earlier work, close warning ----
  window.addEventListener('storage', (e) => {
    if (e.key !== key) return;
    const s = rsOnStorage(e.newValue, pending, aliases);   // this tab's unsaved changes stay on top
    if (s) {
      // The card the rater is on, or the one still held from before (Back's, or an earlier event's) while focus is in
      // the bar. Hiding it would drop focus and their place, so it is held until another card becomes current. One
      // already hidden (the last card, rated in the zoom view, which stays on it) stays hidden.
      const on = currentCard();
      const card = on != null ? on : heldId;
      const verdictOf = () => (card != null && state.cards[card] && state.cards[card].verdict) || null;
      const was = verdictOf();
      state = s;
      if (hideOn) hidePass(hidden.has(card) ? null : card);   // every other card the other tab decided hides, silently
      paintAll();
      const v = verdictOf();
      if (v !== was) {
        announce(`${byId.get(card).label}: ${v ? `${labels[v] || v}, set` : 'verdict cleared'} in another tab.`);
      }
    }
  });
  window.addEventListener('beforeunload', (e) => {
    if (saveFailed && dirty) {
      e.preventDefault();
      e.returnValue = '';
    }
  });
  const orphans = ls ? rsOrphans(ls, cfg.sheet, key, aliases) : [];
  if (orphans.length) {
    const decided = orphans.reduce((n, o) => n + (o.decided || 0), 0);
    const lists = orphans.filter((o) => !o.backup).length;
    const backups = orphans.length - lists;
    $('rs-orphans-text').textContent =
      (lists ? `Earlier work for this sheet with another item list: ${decided} decided.` : '') +
      (backups ? ` ${backups} backup${backups > 1 ? 's' : ''} of unreadable stored work.` : '') +
      ' Nothing is deleted; download a copy to keep it.';
    $('rs-orphans').hidden = false;
    $('rs-orphans-dl').addEventListener('click', () => download(
      {sheet: cfg.sheet, exported_at: now(), entries: orphans}, rsExportName(`${cfg.sheet}_earlier_work`, null, new Date())));
  }

  hidePass();
  paintAll();
  paintAdjust();
  paintUndo();
  setActive(rsNextUndecided(order, state, null));
  const restored = order.filter((id) => rsDecided(state, id)).length;
  $('rs-restore').textContent = `${restored} of ${order.length} restored from this browser.`;
  announce($('rs-restore').textContent);
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {rsStateKey, rsEmptyState, rsParse, rsBackup, rsBootstrap, rsResolve, rsQueue, rsReplay,
                    rsUpdate, rsApply, rsView, rsHidePass, rsClickHides, rsUndoKey, rsUndoLoad, rsUndoPush,
                    rsUndoPop, rsUndoAction, rsNextUndecided, rsKeyAction, rsExport, rsOrphans,
                    rsCommit, rsOnStorage, rsKeyTarget, rsCloseDue, rsCloseFocus, rsIsLookKey, rsHeldPitch,
                    rsViewDomId, rsStepView, rsHotSpots, rsPinLabel, rsViewerConfig, rsFitBox,
                    rsZoomLayout, rsZoomFocus, rsCloseView, rsLookStep, rsExportName, rsUiKey, rsCarryOver,
                    rsLegacyState, rsCarryAtBoot, rsCarryWrites, rsCarryMessage, rsStepCard, rsZoomSrc, rsVerdictInputIgnored,
                    RS_INPUT_LOCK_MS, rsBack, rsBackHidden, rsLockView, rsTimeKey, rsTimeParse, rsTimeMerge, rsTimeSave, rsClockStep, rsSittingStep,
                    rsTimeCarry, rsTimeCarryAtBoot, rsTimer, rsTimingExport, rsVerdictThenTiming, RS_IDLE_MS,
                    RS_SITTING_GAP_MS, RS_TIME_TICK_MS};
}
