# Review sheets: `sidewalk_panorama_tools.review_sheet`

One self-contained HTML page of image cards for a person to rate, built from Python. Every sheet gets the same
behaviour: verdict buttons (click again to clear), a note per card, a zoom view with a Pannellum look-around,
Project Sidewalk's own image adjustments (shadows, brightness, contrast), browser storage that survives a reload
and a second tab, number-key shortcuts, Undo, Hide decided, and a JSON export of the verdicts.

The module was moved here from sidewalk-auto-labeler (`scripts/review_sheet.py` at `43debb8`,
[#276](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/276)), so the consumers that build rating
pages share one copy instead of vendoring it. Issue and PR numbers in its code comments are that repo's unless they
say otherwise. It is installed with the package (since 1.5.0); it needs only the standard library.

**Card pages only.** One verdict per card, two or more answers. A page that needs several fields per card, or a
reason required for some answers, is not this module yet.

## Building a page

```python
from pathlib import Path
from sidewalk_panorama_tools.review_sheet import build_card_sheet, pano_script

out = Path('sheet')
html = build_card_sheet(
    sheet='tilt_check', title='Is this panorama level?', intro_html='<p>Rate each panorama.</p>',
    question='is the panorama level?',
    verdicts=[('level', 'level'), ('slight_tilt', 'slight tilt'), ('cant_tell', "can't tell")],
    cards=[{'id': '1234', 'label': 'Card 1', 'img': 'img/1234.jpg',
            'alt': 'Card 1: the whole panorama, flattened', 'pano_id': '1234'}],
    export_label='rater1')
(out / 'index.html').write_text(html, encoding='utf-8', newline='\n')
(out / 'pano' / '1234.js').write_text(pano_script('1234', jpeg_bytes), encoding='ascii')
```

`build_card_sheet`'s docstring lists every argument. The ones a new sheet usually wants:

- `bind`: a string mixed into the items hash (rater, rubric version, image set). Another bind is another storage
  key and another export hash, so no page inherits ratings made on another. With a bind, a rebuild of the same
  sheet (cards added or dropped) carries the earlier version's verdicts over when it is first opened.
- `views`, `marks`, `pins`, `aside_html`: several photos per card (each numbered above the photo; a single one has no
  number, there or in the zoom view), an SVG overlay, labelled look-around pins, and trusted HTML beside the verdict buttons.
- `reference_html`: calibration examples in a collapsible section under the intro.
- `verdict_aliases`: for a sheet whose answers were renamed after rating began.
- `export_meta`: a JSON-able dict copied into the export as `meta`.
- `input_lock_ms`: verdict input is ignored for this long after each card is shown (default 400 ms), so a
  double-click or a held key cannot rate the next card too.

The page is opened from disk. Its only network fetch is Pannellum 2.5.7 from jsDelivr, with subresource
integrity, on the first look-around; `pano_script` writes the panorama as a script that sets a `data:` URI,
because a page opened from disk cannot hand a `file:` image to WebGL.

For a masked rating (the rater must not see a model's answer or an earlier verdict), leave those out of the card's
caption, notice and aside: the page shows everything it is given.

## Keys

With number-key shortcuts on (a box in the bar, remembered for all sheets): `1`-`9` rate the current card with the
first nine answers and move to the next undecided card, `0` clears, `Enter` opens the zoom view and `Esc` closes
it, `n` goes to the next undecided card, `b` (or Back to last rated) goes back to the card rated last, and again
further back, and `Ctrl+Z` (or Undo) undoes the last verdict change. A sheet may have more than nine answers:
the later ones have no key and are reached by click or Tab. In the zoom view
`←`/`→` step through the cards, `[`/`]` through a card's photos, `m` toggles marks and `L` loads the look-around
on a sheet that loads it on demand. Keys never act in a text field, on a key repeat, or on a hidden card.
Once the zoom view closes, keys act on the card it ended on, also when pressed straight away (a verdict key within
`input_lock_ms` of that card being shown is still ignored); after the last card is decided there, focus goes to Export
instead.

**Back to last rated** moves to the decided card with the newest verdict time older than the current card's
(cleared cards do not count; a carried-over verdict counts once confirmed). With Hide decided on, that card is
shown while it is current and hidden again when you move on. It changes nothing: Undo still undoes the last
verdict change, wherever you are.

**Two tabs on one page.** A verdict given in one tab shows in the other. With Hide decided on, a card another tab
decides hides here too, except the one you are on (it has focus, is open in the zoom view, or is the one Back went
to). That one is held: it stays shown with its new verdict, also while focus is in the bar, until another card
becomes current or you press Next undecided. A new or cleared verdict on the card you are on is announced to screen
readers; nothing else from the other tab is.

**The input lockout.** For 400 ms after a card is shown (`input_lock_ms`), a verdict click or key is ignored, so a
double-click or a held key cannot rate the next card too. While it is on, the verdict buttons fade and their
border turns dashed, and they carry `aria-disabled="true"`; nothing is announced.

## Storage keys

All in the browser's `localStorage`. These are pinned by `tests/test_review_sheet_parity.py`: a changed key
starts every part-rated page empty.

| Key | Holds |
|---|---|
| `reviewsheet:<sheet>:<items_sha>` | the verdicts, notes and review notes for one item list |
| `reviewsheet:<sheet>:<items_sha>:corrupt-<time>` | a stored value that could not be read, kept unchanged |
| `reviewsheet-undo:<sheet>:<items_sha>` | the undo stack |
| `reviewsheet-time:<sheet>:<items_sha>` | timing (below): never read or written by anything that handles verdicts |
| `reviewsheet-adjust:<sheet>` | the image-adjustment sliders |
| `reviewsheet-ui:<sheet>` | whether Hide decided is ticked |
| `reviewsheet-prefs` | number-key shortcuts and the level grid, for all sheets |

Nothing is ever deleted. Work saved under another item list of the same sheet is offered for download.

## The export

Export JSON downloads `<sheet>[__<label>]__<YYYY-MM-DD_HHMM>.json` (local time); `newest_export()` finds the
latest in a folder. Its keys, in order: `sheet`, `items_sha256_16` (`items_sha` of the card ids and the bind),
`exported_at`, `image_adjustments`, `review_notes`, `verdicts` (card id to answer or `null`), `cards`, then
`verdict_aliases` and `meta` when the sheet has them. A card has `verdict`, `note` and `looked_around`, plus
`adjust` (rated with an adjustment off default), `verdict_was` (read under an old answer), `rated_at` (ISO UTC) and
`carried` (came from an earlier version of the page) when they apply. Only cards the rater touched appear.
Since 1.5.0 (`export_version: 2`) the export also has, after those and before `meta`:

- `timing`: below.
- `export_version`: `2`. An export without it is version 1.
- `rubric`: `{version, sha256, text}`, what the rater was asked. `text` is canonical JSON (sorted keys, compact,
  UTF-8) of the question, the answers (`{value, label, hint?}`), `intro_html`, `reference_title` and
  `reference_html`; reference examples carrying a `data:` URI (in a URL attribute such as `src`, a `srcset`
  candidate, or a CSS `url()`) are recorded by their sha256 (`reference_sha256`) instead. `sha256` is the full sha256
  of `text`, so it can be recomputed from the export alone. `version` is `build_card_sheet`'s optional `rubric_version` (else `null`). The page builds all of it: a
  caller passes nothing new.
- `bind_sha256_16` (`bind_sha(bind)`, or `null`), `n_items` (the number of cards on the page) and `builder`:
  `{package_version, code_sha256_16}`, one hash over `review_sheet.py` and its three assets, so an export names
  the code that built its page whatever the version says.

`verify_export(obj, ids=None, bind=None)` checks one: the rubric hash always; with the card ids (keep them: the
export lists only cards the rater touched) `items_sha256_16` and `n_items`; with the bind, `bind_sha256_16`. It
raises `ValueError` on the first mismatch.

## Timing

How long each card was worked on, for reporting rating effort. It is kept in its own storage key, never inside the
verdict state, so undo, a re-rate or a clear cannot reach it, and a timing save that fails (storage full) costs
nothing: no banner, no leave warning, and the verdict was already saved and announced before the timing step ran.

- **Active time** is counted on `performance.now()` while the tab is visible, and stops 60 s after the last input
  (a key, a click, a pointer move, a wheel turn or a scroll, listened for on `window` in the capture phase). A
  page left open is not time worked.
- **The current card** is the zoom view's card, else the grid card holding focus. `active_ms` is time as the
  current card, not time on screen: in the grid, time before a mouse click goes to the card focused before it,
  and Tab stamps each card it passes. Time with no current card counts toward the sitting only.
- **`first_shown_at`** is the first time a card became current, **`views`** how many times it did, and
  **`first_rated_at`** the time of its first verdict, never moved by a re-rate, a clear or Undo.
- **Sittings** split on wall time: a new one at each page load, and when active time resumes more than 30 minutes
  after the current sitting's last active moment (wall time, because `performance.now()` can stop while a laptop
  sleeps). A sitting with no active time is never written.
- **Saving** merges with what is stored (the earliest first times, the largest `active_ms` and `views`, sittings
  matched by start), on a current-card change, when the tab is hidden, on `pagehide`, before an export and every
  15 s while something changed. Two tabs open on one page keep the larger of their counts, not the sum.
- **Carry-over.** When this page's timing key is empty and the page has a `bind` (and carry-over on), timing from
  the sheet's other timing keys with the same bind is merged in, whether or not the verdict key exists. Carried
  sittings are marked `carried: true`; a carried card's `active_ms` is the largest any earlier version recorded.

The export's `timing` holds `cards` (`{first_shown_at, first_rated_at, active_ms, views}` per card, in page
order, for cards that were ever current), `sittings` (`{start, end, active_ms}`, plus `carried: true` when
carried), `active_ms_total` (this page's own sittings), `active_ms_total_with_carried`, `cards_rated` and
`tz_offset_min` (the local offset, minutes east of UTC; every time is ISO UTC with a `Z`). On a page with carried
timing a card's `active_ms` continues from the carried value while `active_ms_total` leaves carried sittings out, so
the cards' `active_ms` can add up to more than `active_ms_total`; compare them with
`active_ms_total_with_carried`. An export without
`timing` (from a page built before 1.5.0) is still valid.

## Accessibility

Every image has alt text (a card without one is refused at build time) and every control is a real button, box or
field with a label. The whole page works from the keyboard, with a visible focus ring; the zoom view is a modal
dialog that returns focus to the photo that opened it. Verdict buttons expose their state with `aria-pressed` and a
check mark, not colour alone; changes are announced in a polite live region. Back to last rated is a labelled
button with its key named (`aria-keyshortcuts`), and the lockout cue is a dashed border as well as a fade. Marks are drawn with a dark casing so
they read on any ground. Smooth scrolling is off under `prefers-reduced-motion`.

## Tests

`tests/test_review_sheet.py`, `_parity.py`, `_timing.py`, `_export.py` and `_back.py` run the module's JavaScript
under node, as pure functions, and check the built HTML. `tests/test_review_sheet_browser.py` drives a built page in
headless Chrome, for the wiring those cannot reach. Without node or Chrome they skip locally and fail under CI.
`tests/test_review_sheet_package.py` holds the move to its source: the vendored script's git blob id, pages built
here against pages the source module built (`tests/fixtures/review_sheet/golden/`, made by its `make_golden.py`
from the source repo's own files), and the `package-data` globs. The CI wheel step builds the same golden pages
from the installed wheel.
