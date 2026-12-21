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
- `views`, `marks`, `pins`, `aside_html`: several photos per card, an SVG overlay, labelled look-around pins, and
  trusted HTML beside the verdict buttons.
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
it, `n` goes to the next undecided card, `Ctrl+Z` (or Undo) undoes the last verdict change. In the zoom view
`←`/`→` step through the cards, `[`/`]` through a card's photos, `m` toggles marks and `L` loads the look-around
on a sheet that loads it on demand. Keys never act in a text field, on a key repeat, or on a hidden card.

## Storage keys

All in the browser's `localStorage`. These are pinned by `tests/test_review_sheet_parity.py`: a changed key
starts every part-rated page empty.

| Key | Holds |
|---|---|
| `reviewsheet:<sheet>:<items_sha>` | the verdicts, notes and review notes for one item list |
| `reviewsheet:<sheet>:<items_sha>:corrupt-<time>` | a stored value that could not be read, kept unchanged |
| `reviewsheet-undo:<sheet>:<items_sha>` | the undo stack |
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

## Accessibility

Every image has alt text (a card without one is refused at build time) and every control is a real button, box or
field with a label. The whole page works from the keyboard, with a visible focus ring; the zoom view is a modal
dialog that returns focus to the photo that opened it. Verdict buttons expose their state with `aria-pressed` and a
check mark, not colour alone; changes are announced in a polite live region. Marks are drawn with a dark casing so
they read on any ground. Smooth scrolling is off under `prefers-reduced-motion`.

## Tests

`tests/test_review_sheet.py` and `tests/test_review_sheet_parity.py` run the module's JavaScript under node (there
is no browser harness; without node they skip locally and fail under CI) and check the built HTML.
`tests/test_review_sheet_package.py` holds the move to its source: the shipped assets' git blob ids, pages built
here against pages the source module built (`tests/fixtures/review_sheet/golden/`, made by its `make_golden.py`
from the source repo's own files), and the `package-data` globs. The CI wheel step builds the same golden pages
from the installed wheel.
