"""Shared review-sheet module (#222): one self-contained HTML page of image cards to rate.

A sheet script picks its items and writes their images; this module turns them into a page
with the behaviour every sheet shares: verdict toggle buttons, a note per card, a zoom view
with a Pannellum look-around, Project Sidewalk's own image adjustments, browser storage with
read-modify-write saves, number-key shortcuts, hide-decided passes and a JSON export whose
shape matches the NoSidewalk export on #221. The behaviour lives in _review_sheet/review_sheet.js
and the layout in _review_sheet/review_sheet_page.html (package data beside this module); both
are inlined at build time, because a page opened from disk cannot load module imports.

Usage:
    from sidewalk_panorama_tools.review_sheet import build_card_sheet, pano_script
    html = build_card_sheet(
        sheet='tilt_check_223', title='Is this panorama level?', intro_html='<p>...</p>',
        question='is the panorama level?',
        verdicts=[('level', 'level'), ('slight_tilt', 'slight tilt'), ('cant_tell', "can't tell")],
        cards=[{'id': '1234', 'label': 'Card 1', 'img': 'img/1234.jpg',
                'alt': 'Card 1: the whole panorama, flattened', 'pano_id': '1234'}],
        export_label='rater1')
    (out / 'index.html').write_text(html, encoding='utf-8', newline='\\n')
    (out / 'pano' / '1234.js').write_text(pano_script('1234', jpeg_bytes), encoding='ascii')

The export downloads as ``<sheet>[__<label>]__<YYYY-MM-DD_HHMM>.json`` (local time); newest_export()
finds the latest one in a folder. The export's items_sha256_16 is items_sha() of the card ids. (In the
frozen NoSidewalk export on #221 the same key hashes card numbers 1 to 58 instead.)

The module is for card-based GT pages: one verdict per card. It was moved here from
sidewalk-auto-labeler (scripts/review_sheet.py at 43debb8, sidewalk-panorama-tools#276); issue and PR
numbers in it and its assets are that repo's. See docs/review-sheet.md.
"""
import base64
import hashlib
import html
import json
import re
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path

from . import __version__


def _asset(*parts):
    """The text of a file in the package's ``_review_sheet/`` data directory, e.g. ``_asset('vendor',
    'PanoImageAdjustments.js')``. Joined with ``/`` one part at a time: a multi-argument ``joinpath`` fails on
    Python 3.9 for a package imported from a zip."""
    p = resources.files('sidewalk_panorama_tools') / '_review_sheet'
    for part in parts:
        p = p / part
    return p.read_text(encoding='utf-8')


EXPORT_VERSION = 2      # 2 (#276): the export adds rubric, bind_sha256_16, n_items and builder; 1 had none of them
# The files builder.code_sha256_16 covers, in this order: the module and the three assets it inlines into a page.
BUILDER_FILES = ('review_sheet.py', 'review_sheet.js', 'review_sheet_page.html', 'vendor/PanoImageAdjustments.js')


def _builder_files():
    """{name: bytes} of BUILDER_FILES, as installed (the module beside its ``_review_sheet/`` data)."""
    root = resources.files('sidewalk_panorama_tools')
    out = {}
    for name in BUILDER_FILES:
        p = root / 'review_sheet.py' if name == 'review_sheet.py' else root / '_review_sheet'
        if name != 'review_sheet.py':
            for part in name.split('/'):
                p = p / part
        out[name] = p.read_bytes()
    return out


def _code_sha(files):
    """First 16 hex of one sha256 over the builder's files in BUILDER_FILES order, each fed as its name, its
    length and its bytes (so bytes moved from one file to the next change the hash)."""
    if list(files) != list(BUILDER_FILES):
        raise ValueError(f'the builder hash needs exactly {BUILDER_FILES}, in that order')
    h = hashlib.sha256()
    for name, data in files.items():
        h.update(f'{name}\0{len(data)}\0'.encode('utf-8'))
        h.update(data)
    return h.hexdigest()[:16]


def code_sha256_16():
    """The export's builder.code_sha256_16: which code built the page, whatever the version number says.

        >>> len(code_sha256_16())
        16
    """
    return _code_sha(_builder_files())


_CSS_DATA_URL = re.compile(r'''url\(\s*["']?\s*data:''', re.IGNORECASE)


# The attributes whose value is a URL markup loads or links to, and those that list several (image candidates). Any
# other attribute is text: alt="Data: 2024 capture" is prose (#278 closing check C1).
_URL_ATTRS = frozenset(('src', 'href', 'xlink:href', 'poster', 'data', 'background', 'lowsrc', 'action', 'formaction'))
_SRCSET_ATTRS = frozenset(('srcset', 'imagesrcset'))


class _DataUriFinder(HTMLParser):
    """Finds a data: URI where markup loads one: a URL attribute (_URL_ATTRS) whose value is one, a srcset candidate
    that is, or a CSS url(data:...) in a style attribute or a <style> element. Attribute values arrive with entities
    decoded, so url(&quot;data:...&quot;) counts. Text, a text attribute (alt, title), and data: anywhere else in a
    value (a URL's query) do not: prose keeps its wording in the rubric (#278 review 1 S1, review 2 A1)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = False
        self._in_style = False

    def handle_starttag(self, tag, attrs):
        self._in_style = tag == 'style'
        for name, value in attrs:
            v = (value or '').strip()
            if name in _URL_ATTRS and v.lower().startswith('data:'):
                self.found = True
            elif name == 'style' and _CSS_DATA_URL.search(v):
                self.found = True
            elif name in _SRCSET_ATTRS and any(c.strip().lower().startswith('data:') for c in v.split(',')):
                self.found = True

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self._in_style = False

    def handle_endtag(self, tag):
        self._in_style = False

    def handle_data(self, data):
        if self._in_style and _CSS_DATA_URL.search(data):
            self.found = True


def _has_data_uri(markup):
    """Whether markup loads a data: URI (_DataUriFinder).

        >>> _has_data_uri('<img src="data:image/png;base64,AA" alt="x">'), _has_data_uri('<p>Metadata: none</p>')
        (True, False)
    """
    f = _DataUriFinder()
    f.feed(markup)
    f.close()
    return f.found


def _rubric(question, verdicts, hints, intro_html, reference_title, reference_html, version):
    """The export's ``rubric``: {version, sha256, text}. text is canonical JSON (sorted keys, compact, UTF-8) of what
    the rater was shown as the task: the question, the answers with their hints, the intro and the reference
    section. reference_html carrying an inline ``data:`` URI (in a URL attribute such as src, or a CSS ``url()``) is
    embedded by its sha256 (reference_sha256) instead, to keep the page and the export small. sha256 is the full sha256 of text's UTF-8 bytes, so a reader recomputes
    it from the export alone (verify_export)."""
    vs = []
    for v, label in verdicts:
        d = {'value': v, 'label': label}
        if hints.get(v):
            d['hint'] = hints[v]
        vs.append(d)
    body = {'question': str(question), 'verdicts': vs, 'intro_html': str(intro_html),
            'reference_title': str(reference_title)}
    if reference_html is not None and _has_data_uri(str(reference_html)):
        body['reference_sha256'] = hashlib.sha256(str(reference_html).encode('utf-8')).hexdigest()
    else:
        body['reference_html'] = None if reference_html is None else str(reference_html)
    text = json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return {'version': version, 'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(), 'text': text}


def verify_export(obj, ids=None, bind=None):
    """Checks a version-2 export against what can be recomputed, raising ValueError on the first mismatch.

    Always: rubric.sha256 is the sha256 of rubric.text. With ``ids`` (the card ids the caller kept; the export
    does not list cards never touched): items_sha256_16 is items_sha(ids, bind) and n_items is len(ids). With
    ``bind``: bind_sha256_16 is bind_sha(bind).

        >>> verify_export({'rubric': {'text': '{}', 'sha256': hashlib.sha256(b'{}').hexdigest()}})
    """
    rubric = obj.get('rubric') if isinstance(obj, dict) else None
    if not isinstance(rubric, dict) or not isinstance(rubric.get('text'), str):
        raise ValueError('not a version-2 review-sheet export: no rubric text')
    if hashlib.sha256(rubric['text'].encode('utf-8')).hexdigest() != rubric.get('sha256'):
        raise ValueError('rubric.sha256 is not the sha256 of rubric.text')
    if ids is not None:
        ids = list(ids)
        if items_sha(ids, bind) != obj.get('items_sha256_16'):
            raise ValueError('items_sha256_16 does not match these ids' + ('' if bind is not None else ' (no bind given)'))
        if obj.get('n_items') != len(ids):
            raise ValueError(f"n_items is {obj.get('n_items')!r}, not {len(ids)}")
    if bind is not None and obj.get('bind_sha256_16') != bind_sha(bind):
        raise ValueError('bind_sha256_16 does not match this bind')


SHEET_RE = re.compile(r'[a-z0-9_-]+\Z')
ID_RE = re.compile(r'[A-Za-z0-9_.:-]+\Z')
PANO_ID_RE = re.compile(r'[A-Za-z0-9_.-]+\Z')   # also a file name: no ':' (an NTFS stream on Windows)
# Names an id must not take: the page keys plain JS objects by id (review N8).
JS_RESERVED = frozenset({'__proto__', 'constructor', 'hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable',
                         'toLocaleString', 'toString', 'valueOf', '__defineGetter__', '__defineSetter__',
                         '__lookupGetter__', '__lookupSetter__'})
VERDICT_RE = re.compile(r'[a-z0-9_]+\Z')
MIN_VERDICTS = 2                        # no maximum since #276; keys 1..9 rate with the first nine, 0 clears
KEYED_VERDICTS = 9                      # answers past the ninth are reached by click or Tab
PANO_DIR = 'pano'                       # where pano_script files sit, relative to the page
INPUT_LOCK_MS = 400                     # verdict-input lockout after a card is shown (#246); JS RS_INPUT_LOCK_MS
LEGACY_SHAPES = ('cw274_v1',)           # legacy_import shapes rsLegacyState reads
EXPORT_LABEL_RE = re.compile(r'[^A-Za-z0-9._-]')   # rsExportName's twin: these become '_'


def items_sha(ids, bind=None):
    """sha256 over the sorted ids (as strings) in compact JSON, first 16 hex characters.

    Order-insensitive, and 1 and '1' agree:
        >>> items_sha(['b', 'a']) == items_sha(['a', 'b']) and items_sha([1]) == items_sha(['1'])
        True

    ``bind`` (a string, e.g. a hash of the rater, the rubric and the images) is mixed in, so
    the same ids under another bind get another hash, and so another storage key and export
    (NoSidewalk stretch sheet, #220). Without it the hash is the one sheets have always had:
        >>> items_sha(['a'], bind='x') != items_sha(['a']) == items_sha(['a'], bind=None)
        True
    """
    ids = sorted(str(i) for i in ids)
    if bind is None:
        text = json.dumps(ids, separators=(',', ':'))
    else:
        text = json.dumps({'bind': str(bind), 'ids': ids}, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def bind_sha(bind):
    """First 16 hex of sha256(bind), or None without a bind: the page stores it in its state, and
    carries verdicts over only from states with the same value.

        >>> bind_sha(None) is None and len(bind_sha('rater=rater1')) == 16
        True
    """
    return None if bind is None else hashlib.sha256(str(bind).encode('utf-8')).hexdigest()[:16]


def newest_export(directory, sheet, label=None):
    """The newest export of a sheet in a folder, or None: ``<sheet>[__<label>]__<YYYY-MM-DD_HHMM>.json``,
    names compared by their timestamp (a browser's ``... (1).json`` copy of the same minute counts as later).

        >>> newest_export('.', 'no_such_sheet') is None
        True
    """
    stem = re.escape(EXPORT_LABEL_RE.sub('_', str(sheet)))
    if label:
        stem += '__' + re.escape(EXPORT_LABEL_RE.sub('_', str(label)))
    pat = re.compile(stem + r'__(\d{4}-\d{2}-\d{2}_\d{4})(?: \((\d+)\))?\.json\Z')
    found = []
    for p in Path(directory).glob('*.json'):
        m = pat.match(p.name)
        if m:
            found.append(((m.group(1), int(m.group(2) or 0)), p))
    return max(found)[1] if found else None


def _check_id(value, what, pattern=ID_RE):
    if value is None or isinstance(value, bool):
        raise ValueError(f'{what} is {value!r}')
    s = str(value)
    if not pattern.match(s) or s in JS_RESERVED or s in ('.', '..'):
        raise ValueError(f'{what} {value!r} must match {pattern.pattern} and not be a reserved name')
    return s


def pano_script(pano_id, jpeg_bytes):
    """The pano/<pano_id>.js file the zoom view loads: it sets window.PANO[pano_id] to a
    data: URI, because a page opened from disk cannot hand a file: image to WebGL."""
    pid = _check_id(pano_id, 'pano_id', PANO_ID_RE)
    data = base64.b64encode(jpeg_bytes).decode('ascii')
    return f'window.PANO = window.PANO || {{}}; window.PANO[{json.dumps(pid)}] = "data:image/jpeg;base64,{data}";\n'


def _json_for_script(obj):
    """JSON safe inside <script>: '<' is escaped, so no '</script>' or '<!--' can appear."""
    return json.dumps(obj, ensure_ascii=True).replace('<', '\\u003c')


def _verdict_buttons(verdicts, card_id=None, hints=None):
    hints = hints or {}
    e = html.escape
    data_id = f' data-id="{e(card_id)}"' if card_id is not None else ''
    # Only the first nine show a digit: there is no key for a tenth answer.
    return '\n'.join(
        f'        <button type="button" data-verdict="{e(v)}"{data_id} aria-pressed="false">'
        + (f'<span class="rs-key" aria-hidden="true">{i}</span> ' if i <= KEYED_VERDICTS else '') + f'{e(t)}'
        + (f'<span class="rs-hint"><span class="rs-sr">: </span>{e(hints[v])}</span>' if hints.get(v) else '')
        + '</button>'
        for i, (v, t) in enumerate(verdicts, 1))


MARK_ROLES = ('line', 'post', 'arrow')


def view_dom_id(prefix, card_id, k):
    """Element id of a card's photo k (1-based): photo 1 keeps the plain card ids (``open-<id>``,
    ``img-<id>``) so every single-image path still works; photo k > 1 is ``<prefix><id>~<k>``,
    and '~' cannot occur in a card id, so no two cards' ids collide. review_sheet.js has the twin."""
    return f'{prefix}{card_id}' if k == 1 else f'{prefix}{card_id}~{k}'


def _num(v, what):
    if isinstance(v, bool):
        raise ValueError(f'{what} is {v!r}')
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f'{what} is {v!r}') from None
    if f != f or f in (float('inf'), float('-inf')):
        raise ValueError(f'{what} is {v!r}')
    return f


def _norm_marks(marks, where):
    """Marks drawn over a view: ``{'kind': 'polyline', 'points': [[x, y], ...], 'role': 'line'|'post'|'arrow'}``
    or ``{'kind': 'label', 'x': x, 'y': y, 'text': 'A'}``, in percent of the image (0-100; a point may lie a
    little outside, the overlay clips it)."""
    out = []
    for i, m in enumerate(marks or []):
        w = f'{where} mark {i}'
        kind = m.get('kind')
        if kind == 'polyline':
            pts = [[round(_num(x, w), 3), round(_num(y, w), 3)] for x, y in m.get('points') or []]
            if len(pts) < 2:
                raise ValueError(f'{w}: a polyline needs two points')
            role = m.get('role', 'line')
            if role not in MARK_ROLES:
                raise ValueError(f'{w}: role {role!r} is not one of {MARK_ROLES}')
            out.append({'kind': 'polyline', 'points': pts, 'role': role})
        elif kind == 'label':
            text = str(m.get('text') or '')
            if not text.strip():
                raise ValueError(f'{w}: a label needs text')
            out.append({'kind': 'label', 'x': round(_num(m.get('x'), w), 3), 'y': round(_num(m.get('y'), w), 3),
                        'text': text})
        else:
            raise ValueError(f'{w}: kind {kind!r} is not polyline or label')
    return out


def _zoom_imgs(d, where):
    """The optional zoom-view images of a card or photo: zoom_img (sharper, larger) and zoom_img_clean
    (the same without baked-in marks, shown while marks are off)."""
    out = {}
    for k in ('zoom_img', 'zoom_img_clean'):
        if d.get(k) is not None:
            if not str(d[k]).strip():
                raise ValueError(f'{where} has an empty {k}')
            out[k] = str(d[k])
    return out


def _norm_view(v, where):
    """One entry of a card's ``views``, checked and reduced to the keys the page uses."""
    for k in ('img', 'alt'):
        if not str(v.get(k) or '').strip():
            raise ValueError(f'{where} has no {k}')
    n = {'img': str(v['img']), 'alt': str(v['alt']), 'caption': str(v.get('caption') or '')}
    n.update(_zoom_imgs(v, where))
    if v.get('pano_id') is not None:
        n['pano_id'] = _check_id(v['pano_id'], f'{where} pano_id', PANO_ID_RE)
    for k in ('yaw', 'pitch'):
        if v.get(k) is not None:
            n[k] = _num(v[k], f'{where} {k}')
    n['marks'] = _norm_marks(v.get('marks'), where)
    pins = []
    for i, p in enumerate(v.get('pins') or []):
        text = str(p.get('text') or '')
        if not text.strip():
            raise ValueError(f'{where} pin {i} has no text')
        pins.append({'yaw': _num(p.get('yaw'), f'{where} pin {i} yaw'),
                     'pitch': _num(p.get('pitch', 0.0), f'{where} pin {i} pitch'), 'text': text})
    n['pins'] = pins
    return n


def _marks_svg(marks):
    """The static SVG overlay for a view's marks: a dark casing under every line and letter, so a mark
    reads on any ground and not by colour alone. Empty when there are no marks.

    Each polyline is drawn twice: ``rs-mk-case`` (the casing) then ``rs-mk-top`` (the colour), both also
    carrying ``rs-mk-<role>``. The layer class must not be a role name: role ``line`` once shared the top
    layer's class, so its casing was drawn as a second yellow line (review 1 S1)."""
    if not marks:
        return ''
    e = html.escape
    parts = []
    for m in marks:
        if m['kind'] == 'polyline':
            pts = ' '.join(f'{x:g},{y:g}' for x, y in m['points'])
            parts.append(f'<polyline class="rs-mk-case rs-mk-{m["role"]}" points="{pts}"/>'
                         f'<polyline class="rs-mk-top rs-mk-{m["role"]}" points="{pts}"/>')
        else:
            parts.append(f'<text class="rs-mk-label" x="{m["x"]:g}" y="{m["y"]:g}">{e(m["text"])}</text>')
    return ('<svg class="rs-marks" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true" '
            f'focusable="false">{"".join(parts)}</svg>')


def _views_html(c):
    e = html.escape
    cid = c['id']
    n = len(c['views'])
    items = []
    for k, v in enumerate(c['views'], 1):
        cap_id = view_dom_id('cap-', cid, k)
        cap = f'\n            <figcaption id="{e(cap_id)}">{e(v["caption"])}</figcaption>' if v['caption'] else ''
        desc = f' aria-describedby="{e(cap_id)}"' if v['caption'] else ''
        badge = f'<span class="rs-badge" aria-hidden="true">{k}</span>' if n > 1 else ''   # one photo needs no number
        items.append(
            f'''        <li class="rs-view" data-k="{k}">
          <figure>
            <button type="button" class="rs-imgbtn rs-viewbtn" id="{e(view_dom_id('open-', cid, k))}" data-id="{e(cid)}" data-view="{k}"{desc}>
              {badge}<span class="rs-imgwrap"><img id="{e(view_dom_id('img-', cid, k))}" src="{e(v['img'])}" alt="{e(v['alt'])}" loading="lazy">{_marks_svg(v['marks'])}</span><span class="rs-sr">: open photo {k} of {n} in the zoom view</span>
            </button>{cap}
          </figure>
        </li>''')
    # role="list": Safari drops list semantics from a list styled list-style: none (review 1 N6).
    return f'      <ol class="rs-views" role="list" aria-label="Photos 1 to {n}">\n' + '\n'.join(items) + '\n      </ol>'


def _card_html(c, question, verdicts, hints=None):
    e = html.escape
    cid, label = c['id'], c['label']
    notice = (f'\n      <p class="rs-notice" id="notice-{e(cid)}">{e(c["notice"])}</p>'
              if c.get('notice') else '')
    if c.get('views'):
        media = _views_html(c)
    else:
        desc = f' aria-describedby="cap-{e(cid)}"' if c.get('caption') else ''
        media = f'''      <button type="button" class="rs-imgbtn" id="open-{e(cid)}" data-id="{e(cid)}"{desc}>
        <img id="img-{e(cid)}" src="{e(c['img'])}" alt="{e(c['alt'])}" loading="lazy"><span class="rs-sr">: open the zoom view</span>
      </button>'''
        if c.get('caption'):
            media += f'\n      <p class="rs-caption" id="cap-{e(cid)}">{e(c["caption"])}</p>'
    controls = f'''      <fieldset><legend>{e(label)}: {e(question)}</legend>
{_verdict_buttons(verdicts, cid, hints)}
      </fieldset>
      <p class="rs-state" id="state-{e(cid)}">undecided</p>
      <label class="rs-note-label" for="note-{e(cid)}">Note on {e(label)} (optional)</label>
      <textarea id="note-{e(cid)}" data-id="{e(cid)}" rows="1"></textarea>'''
    if c.get('aside_html'):
        controls = (f'      <div class="rs-decide">\n        <div class="rs-decide-main">\n{controls}\n        </div>\n'
                    f'        <div class="rs-aside" id="aside-{e(cid)}">{c["aside_html"]}</div>\n      </div>')
    return f'''    <article class="rs-card" id="card-{e(cid)}" data-id="{e(cid)}" tabindex="-1" aria-labelledby="label-{e(cid)}">
      <h2 id="label-{e(cid)}">{e(label)}</h2>
{media}{notice}
{controls}
    </article>'''


def build_card_sheet(*, sheet, title, intro_html, question, verdicts, cards, export_name=None, export_label=None,
                     reference_html=None, reference_title='Reference examples', level_grid=False, card_min_px=460,
                     verdict_aliases=None, bind=None, export_meta=None, look_on_demand=False, carry_over=True,
                     legacy_import=None, input_lock_ms=INPUT_LOCK_MS, rubric_version=None):
    """One self-contained review page, as a string.

    Args:
        sheet: short slug, [a-z0-9_-]+; names the storage keys and the export.
        title: page title (escaped).
        intro_html: trusted HTML for the intro (the only unescaped string).
        question: the question each card answers (escaped).
        verdicts: two or more (value, label) pairs, or (value, label, hint) triples; values are
            [a-z0-9_]+. A hint is a short line shown under the label inside the button. Keys 1-9 rate with
            the first nine; any later answer is a button without a key.
        cards: dicts with id (the item's identity, e.g. a pano id; [A-Za-z0-9_.:-]+), label
            (display text, e.g. 'Card 12'), img (URL of the card image; a data: URI is kept only in
            the <img>, not repeated in the config), alt, and optional notice, caption (under the
            image, tied to it by aria-describedby, and shown in the zoom view), pano_id (enables
            look-around from pano/<pano_id>.js), yaw and pitch (degrees, where look-around opens),
            zoom_img (a sharper image for the zoom view) and zoom_img_clean (the same without baked-in
            marks: key m and the zoom view's Show marks box swap to it).
        export_label: optional text in the export's file name, e.g. the rater: the download is
            ``<sheet>__<label>__<YYYY-MM-DD_HHMM>.json`` (without a label ``<sheet>__<stamp>.json``).
        export_name: deprecated; its stem (minus .json) becomes export_label when that is not given.
        carry_over: when this page's own storage key holds nothing yet, start from the verdicts saved by
            earlier versions of the page (same sheet and same bind, another card list, e.g. a rebuild with
            added cards). Default on, but it acts only when ``bind`` is given: without one the card id alone
            would match, and a positional id (c001...) on a re-sampled or re-imaged page would get another
            item's verdict. A caller whose ids already name the item and its image can pass any stable
            ``bind`` to opt in (it changes the storage key, so do it on a new sheet, not one being rated).
            Saves from before this field existed carry no bind_sha and are not carried; nothing else is
            ever changed or deleted.
        legacy_import: optional {'key': 'cw274-rate-<label>', 'shape': 'cw274_v1'}: at the same moment,
            read a legacy crosswalk page's saves (read only) to fill cards still undecided. Works when the
            new page sees the old page's localStorage: in Chrome every file:// page shares one (checked
            2026-12-15, Chrome 158); other browsers were not checked.
        reference_html: optional trusted HTML (like intro_html, not escaped) shown under the intro in a
            collapsible section, open by default: calibration examples, say. It is not part of the item
            list, so it never changes the storage key; the export's rubric records it (#276).
        reference_title: that section's summary text (escaped).
        level_grid: draw cyan vertical lines and a red mid-height horizon over the zoom view's
            look-around, with a toggle (on by default) beside Next undecided. Off by default.
        verdict_aliases: optional {old value: new value} for a sheet whose verdicts changed after
            rating began. Stored and earlier work is read through it (the card keeps `verdict_was`
            until rated again), and the export records the map as `verdict_aliases`. Old values
            match [a-z0-9_]+; new values must be among the verdicts.
        card_min_px: the narrowest a card column may be; wider card images want a larger value
            (the tilt sheet passes its strip width, which gives one card per row on a desktop).
        bind: optional string mixed into the items hash (items_sha), so the storage key and the export
            change with it: a sheet passes a hash of whatever a rating depends on besides the ids (the
            NoSidewalk stretch sheet: rater, rubric, card content, images), and no page inherits ratings
            made on another.
        export_meta: optional JSON-able dict, copied into the export as ``meta``.
        look_on_demand: the zoom view opens on the still image and loads the look-around only when asked
            (a button, key ``L``, Shift or not), instead of on opening.
        input_lock_ms: verdict clicks and verdict keys are ignored for this many milliseconds after each
            card is shown (after the page moves on to it, and again once the zoom view's image has
            loaded), so a double-click or a held key cannot rate the next card too; a repeated verdict
            key never counts. Default 400 (the DC G2 stage-2 rule, #246); 0 turns the lockout off. An
            int, recorded in the page config as ``inputLockMs``.
        rubric_version: optional str or int, recorded as the export's rubric.version. The export's ``rubric`` is
            built from the question, the verdicts, intro_html and the reference section whatever is passed here
            (see verify_export); this only names the wording.

    A card gives ``img`` and ``alt`` (one image, as before) or ``views``: a list of photos, each a dict
    with img, alt, caption, and optional pano_id, yaw, pitch (where its look-around opens), zoom_img,
    zoom_img_clean, marks
    (polylines and labels in percent of the image, drawn as an SVG overlay with a Show marks box and
    key ``m``) and pins (``{yaw, pitch, text}``: Pannellum hot spots). The zoom view opens on the photo
    clicked, and ``[`` / ``]`` step through the card's photos. A card may also give ``aside_html``:
    trusted HTML beside its verdict buttons, where elements with ``data-rs-view="k"`` highlight while
    photo k has the pointer or focus. A sheet that passes none of these behaves as before.

    Raises:
        ValueError: bad slug, fewer than two verdicts, a bad or repeated verdict value,
            a bad or duplicate card id (1 and '1' collide), a missing alt or label, a bad pano_id.
    """
    if not SHEET_RE.match(str(sheet)):
        raise ValueError(f'sheet {sheet!r} must match {SHEET_RE.pattern}')
    verdicts = [tuple(v) for v in verdicts]
    if any(len(v) not in (2, 3) for v in verdicts):
        raise ValueError('each verdict is (value, label) or (value, label, hint)')
    hints = {str(v[0]): str(v[2]) for v in verdicts if len(v) == 3 and v[2]}
    verdicts = [(str(v[0]), str(v[1])) for v in verdicts]
    if len(verdicts) < MIN_VERDICTS:
        raise ValueError(f'{len(verdicts)} verdicts: a sheet needs at least {MIN_VERDICTS}')
    values = [v for v, _ in verdicts]
    if len(set(values)) != len(values) or not all(VERDICT_RE.match(v) for v in values):
        raise ValueError(f'verdict values must be distinct and match {VERDICT_RE.pattern}: {values}')
    aliases = {str(k): str(v) for k, v in (verdict_aliases or {}).items()}
    for old_v, new_v in aliases.items():
        if not VERDICT_RE.match(old_v) or new_v not in values:
            raise ValueError(f'verdict alias {old_v!r} -> {new_v!r}: the old value must match '
                             f'{VERDICT_RE.pattern} and the new one must be a verdict')
    cards = list(cards)
    if not cards:
        raise ValueError('a sheet needs at least one card')
    norm, seen = [], set()
    for c in cards:
        cid = _check_id(c.get('id'), 'card id')
        if cid in seen:
            raise ValueError(f'duplicate card id {cid!r}')
        seen.add(cid)
        if c.get('views') is not None:
            views = [_norm_view(v, f'card {cid!r} view {k}') for k, v in enumerate(c['views'], 1)]
            if not views:
                raise ValueError(f'card {cid!r} has an empty views list')
            if c.get('img') is not None or c.get('pano_id') is not None:
                raise ValueError(f'card {cid!r} gives views and also img or pano_id: give one or the other')
            c = dict(c, img=views[0]['img'], alt=views[0]['alt'])
        else:
            views = None
        for k in ('label', 'img', 'alt'):
            if not str(c.get(k) or '').strip():
                raise ValueError(f'card {cid!r} has no {k}')
        n = {'id': cid, 'label': str(c['label']), 'img': str(c['img']), 'alt': str(c['alt'])}
        if views is not None:
            n['views'] = views
        else:
            n.update(_zoom_imgs(c, f'card {cid!r}'))
            if c.get('caption'):
                n['caption'] = str(c['caption'])
        if c.get('aside_html'):
            n['aside_html'] = str(c['aside_html'])
        if c.get('notice'):
            n['notice'] = str(c['notice'])
        if c.get('pano_id') is not None:
            n['pano_id'] = _check_id(c['pano_id'], 'pano_id', PANO_ID_RE)
        for k in ('yaw', 'pitch'):
            if c.get(k) is not None:
                n[k] = float(c[k])
        norm.append(n)

    has_views = any('views' in c for c in norm)
    has_marks = any(v['marks'] for c in norm for v in c.get('views', []))
    has_clean = any('zoom_img_clean' in x for c in norm for x in [c, *c.get('views', [])])
    if export_meta is not None and not isinstance(export_meta, dict):
        raise ValueError('export_meta must be a dict')
    if export_label is None and export_name is not None:
        name = Path(str(export_name)).name
        export_label = name[:-len('.json')] if name.endswith('.json') else name
    if rubric_version is not None and (isinstance(rubric_version, bool) or not isinstance(rubric_version, (str, int))):
        raise ValueError(f'rubric_version must be a str or an int, not {rubric_version!r}')
    if isinstance(input_lock_ms, bool) or not isinstance(input_lock_ms, int) or input_lock_ms < 0:
        raise ValueError(f'input_lock_ms must be an int >= 0 (milliseconds), not {input_lock_ms!r}')
    if legacy_import is not None:
        if (not isinstance(legacy_import, dict) or not str(legacy_import.get('key') or '').strip()
                or legacy_import.get('shape') not in LEGACY_SHAPES):
            raise ValueError(f"legacy_import must be {{'key': <storage key>, 'shape': one of {LEGACY_SHAPES}}}")
        legacy_import = {'key': str(legacy_import['key']), 'shape': legacy_import['shape']}
    keys = ', '.join(f'<kbd>{i}</kbd> {html.escape(t)}' for i, (_, t) in enumerate(verdicts[:KEYED_VERDICTS], 1))
    # The page config: the static HTML already holds each card's aside and marks, so they are not repeated.
    cfg_cards = [{k: v for k, v in c.items() if k != 'aside_html'} for c in norm]
    # A data: URI image stays only in its <img>: the page reads it back from there (rsMount).
    is_data = lambda u: str(u).startswith('data:')                          # noqa: E731
    for c in cfg_cards:
        if 'views' in c:
            c['views'] = [{k: v for k, v in vw.items() if k != 'marks' and not (k == 'img' and is_data(v))}
                          for vw in c['views']]
        if is_data(c['img']):
            del c['img']
    config = {'sheet': sheet, 'itemsSha': items_sha(seen, bind),
              'exportLabel': None if export_label in (None, '') else str(export_label),
              'question': str(question), 'verdicts': verdicts, 'panoDir': PANO_DIR, 'levelGrid': bool(level_grid),
              'verdictAliases': aliases, 'bindSha': bind_sha(bind), 'carryOver': bool(carry_over) and bind is not None,
              'inputLockMs': input_lock_ms, 'cards': cfg_cards}
    if legacy_import is not None:
        config['legacyImport'] = legacy_import
    if has_clean:
        config['clean'] = True
    if has_views:
        config['views'] = True
        config['marks'] = has_marks
        config['lookOnDemand'] = bool(look_on_demand)
    elif look_on_demand:
        config['lookOnDemand'] = True
    if export_meta is not None:
        config['exportMeta'] = export_meta
    # What the export carries as it is (#276): the rubric's wording, the bind hash, the item count, the builder.
    config['exportFields'] = {
        'export_version': EXPORT_VERSION,
        'rubric': _rubric(question, verdicts, hints, intro_html, reference_title, reference_html, rubric_version),
        'bind_sha256_16': bind_sha(bind), 'n_items': len(norm),
        'builder': {'package_version': __version__, 'code_sha256_16': code_sha256_16()}}
    extra_keys = ''
    if has_views:
        extra_keys += ' In the zoom view <kbd>[</kbd> and <kbd>]</kbd> step through the card\'s photos.'
    if has_marks or has_clean:
        extra_keys += ' <kbd>m</kbd> shows or hides the marks.'
    if look_on_demand:
        # Named as a capital L: a lower-case l reads as the digit 1, which rates a card (review 1 S8).
        extra_keys += ' <kbd>L</kbd> (with or without Shift) opens the look-around in the zoom view.'

    vendor = _asset('vendor', 'PanoImageAdjustments.js').replace('export class PanoImageAdjustments',
                                                           'class PanoImageAdjustments', 1)
    fill = {
        'TITLE': html.escape(str(title)),
        'INTRO': intro_html,
        'KEYS_HELP': (f'Keys (when number-key shortcuts are on): {keys}; <kbd>0</kbd> clears. They rate the card '
                      'you are on, then move to the next undecided one. <kbd>Enter</kbd> opens the zoom view and '
                      '<kbd>Esc</kbd> closes it. <kbd>n</kbd> goes to the next undecided card, and <kbd>b</kbd> (or Back '
                      'to last rated) back to the card you rated last; again, further back. In the zoom view a verdict '
                      'click also moves on to the next undecided card, and <kbd>&larr;</kbd> / <kbd>&rarr;</kbd> step '
                      'through the cards (not while looking around). Clicking the chosen verdict again clears it. '
                      '<kbd>Ctrl+Z</kbd> (or Undo) undoes the last verdict change. With Hide decided on (remembered '
                      'for this sheet), a card hides as soon as it is decided.' + extra_keys),
        'REFERENCE': (f'  <details class="rs-panel rs-reference" open>\n    <summary>{html.escape(str(reference_title))}'
                      f'</summary>\n{reference_html}\n  </details>' if reference_html else ''),
        'CARD_MIN': str(int(card_min_px)),
        'N': str(len(norm)),
        'CARDS_HTML': '\n'.join(_card_html(c, question, verdicts, hints) for c in norm),
        'ZOOM_VERDICTS': _verdict_buttons(verdicts, hints=hints),
        'VENDOR_JS': vendor,
        'MODULE_JS': _asset('review_sheet.js'),
        'CONFIG': _json_for_script(config),
    }
    tpl = _asset('review_sheet_page.html')
    return re.sub(r'__RS_([A-Z_]+)__', lambda m: fill[m.group(1)], tpl)

