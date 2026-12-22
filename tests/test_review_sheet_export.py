"""The ground-truth export (#276, commit 3): the rubric's wording, the bind hash, the item count and the builder.

An export read months later must say what the rater was asked, of how many items, built by which code: the page
builds `rubric` itself ({version, sha256, text}: the wording embedded whole, its hash recomputable from the export
alone), so no caller changes; verify_export recomputes what can be recomputed.
"""
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

import sidewalk_panorama_tools
from sidewalk_panorama_tools import review_sheet as rs
from test_review_sheet import run_node, sheet

REPO = Path(__file__).resolve().parent.parent
DATA_IMG = 'data:image/png;base64,iVBORw0KGgo='


def _cfg(page):
    return json.loads(page.split('rsMount(')[-1].rsplit(');', 1)[0])


def _export(tmp_path, page, ratings=(('p:1.x', 'level'),)):
    """The page's export, made by the module's own rsExport from the page's own config."""
    cfg = _cfg(page)
    body = f'''
const cfg = {json.dumps(cfg)};
let s = rs.rsEmptyState();
for (const [id, v] of {json.dumps(list(ratings))}) s = rs.rsApply(s, {{type: 'rate', id, verdict: v, at: '2026-12-21T00:00:00.000Z'}});
console.log(JSON.stringify(rs.rsExport(s, {{sheet: cfg.sheet, itemsSha: cfg.itemsSha, order: cfg.cards.map((c) => c.id),
  adjustments: {{}}, now: 'T', exportFields: cfg.exportFields, exportMeta: cfg.exportMeta}})));
'''
    return json.loads(run_node(tmp_path, body))


def test_export_carries_the_rubric_text_and_builder(tmp_path):
    """rubric.text is canonical JSON of the question, the answers (with hints), the intro and the reference;
    rubric.sha256 is its full sha256; the export also has bind_sha256_16, n_items, builder and export_version 2,
    after the existing keys and before meta. Kills: the hash over something other than the text, a hint or the
    intro left out, a missing builder or count."""
    verdicts = [('level', 'level', 'the horizon is flat'), ('slight_tilt', 'slight tilt'), ('cant_tell', "can't tell")]
    page = sheet(verdicts=verdicts, bind='rater=rater1', rubric_version='v3', export_meta={'r': 1},
                 reference_html='<p>Example <img src="ref/a.jpg" alt="a level pano"></p>', reference_title='Examples')
    e = _export(tmp_path, page)
    assert list(e)[:7] == ['sheet', 'items_sha256_16', 'exported_at', 'image_adjustments', 'review_notes', 'verdicts',
                           'cards']
    assert list(e)[7:] == ['export_version', 'rubric', 'bind_sha256_16', 'n_items', 'builder', 'meta']
    assert e['export_version'] == 2
    rubric = e['rubric']
    assert list(rubric) == ['version', 'sha256', 'text'] and rubric['version'] == 'v3'
    assert rubric['sha256'] == hashlib.sha256(rubric['text'].encode('utf-8')).hexdigest()
    text = json.loads(rubric['text'])
    assert rubric['text'] == json.dumps(text, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    assert text == {'question': 'is it level?', 'intro_html': '<p>Rubric</p>', 'reference_title': 'Examples',
                    'reference_html': '<p>Example <img src="ref/a.jpg" alt="a level pano"></p>',
                    'verdicts': [{'value': 'level', 'label': 'level', 'hint': 'the horizon is flat'},
                                 {'value': 'slight_tilt', 'label': 'slight tilt'},
                                 {'value': 'cant_tell', 'label': "can't tell"}]}
    assert e['bind_sha256_16'] == rs.bind_sha('rater=rater1') and e['n_items'] == 2
    assert e['builder'] == {'package_version': sidewalk_panorama_tools.__version__,
                            'code_sha256_16': rs.code_sha256_16()}
    rs.verify_export(e, ids=['p:1.x', 7], bind='rater=rater1')
    # decision 18: reference examples with an inline image are embedded by hash, not whole
    inline = '<p>Example <img src="' + DATA_IMG + '" alt="x"></p>'
    t2 = json.loads(_cfg(sheet(reference_html=inline))['exportFields']['rubric']['text'])
    assert 'reference_html' not in t2 and t2['reference_sha256'] == hashlib.sha256(inline.encode('utf-8')).hexdigest()
    # only a data: URI counts, as an attribute value or a CSS url(), in any case; prose that says "data:" does not
    # (review 1 S1: a substring match swapped "Metadata: ..." for its hash)
    for html_ in ('<p>Ex <img alt="x" src = \'DATA:image/png;base64,AA\'></p>', '<div style="background: url( data:image/png;base64,AA)"></div>',
                  '<img srcset=data:image/png;base64,AA alt="x">',
                  # review 2 (second review, finding 2): a later srcset candidate, an entity-quoted url(), a <style>
                  '<img srcset="a.jpg 1x, data:image/png;base64,AA 2x" alt="x">',
                  '<div style="background:url(&quot;data:image/png;base64,AA&quot;)"></div>',
                  '<style>.x { background: url(data:image/png;base64,AA) }</style><p class="x">ex</p>',
                  # every URL attribute, not only src
                  '<a href="data:image/png;base64,AA">ex</a>', '<video poster="data:image/png;base64,AA"></video>',
                  '<object data="data:image/png;base64,AA"></object>', '<table background="data:image/png;base64,AA"></table>',
                  '<svg><image xlink:href="data:image/png;base64,AA"/></svg>', '<img lowsrc="data:image/png;base64,AA" alt="x">',
                  '<form action="data:text/html,x"></form>', '<button formaction="data:text/html,x">ex</button>',
                  '<link rel="preload" as="image" imagesrcset="a.jpg 1x, data:image/png;base64,AA 2x">'):
        assert 'reference_sha256' in json.loads(_cfg(sheet(reference_html=html_))['exportFields']['rubric']['text']), html_
    for prose in ('<p>Metadata: taken 2025. No images here.</p>', '<p>Raw data: none</p>', '<a href="ref/data:x.html">ref</a>',
                  # review 2 A1: data: inside a URL's query, and "= data:" in prose
                  '<a href="https://example.com/view?type=data:foo">ref</a>', '<p>Set mode = data: see notes</p>',
                  '<p>In CSS, url(data:...) inlines an image.</p>',
                  # closing check C1: a text attribute that starts with "data:"
                  '<img src="a.jpg" alt="Data: 2024 capture">', '<p title="data: x">t</p>'):
        t = json.loads(_cfg(sheet(reference_html=prose))['exportFields']['rubric']['text'])
        assert t.get('reference_html') == prose and 'reference_sha256' not in t, prose
    t3 = json.loads(_cfg(sheet())['exportFields']['rubric']['text'])
    assert t3['reference_html'] is None and t3['reference_title'] == 'Reference examples'


def test_code_sha_covers_all_four_files():
    """builder.code_sha256_16 is one hash over review_sheet.py and its three assets, in a fixed order, each as
    its name, length and bytes: changing any one file's bytes changes it, and moving bytes between files does too."""
    files = rs._builder_files()
    assert list(files) == ['review_sheet.py', 'review_sheet.js', 'review_sheet_page.html', 'vendor/PanoImageAdjustments.js']
    base = rs._code_sha(files)
    assert base == rs.code_sha256_16() and len(base) == 16
    for name in files:
        changed = dict(files, **{name: files[name] + b' '})
        assert rs._code_sha(changed) != base, name
        # one byte flipped at the same length, so the framing's length cannot be what changes the hash (review 1 S3)
        data = files[name]
        flipped = dict(files, **{name: data[:-1] + bytes([data[-1] ^ 1])})
        assert rs._code_sha(flipped) != base, name
    js = files['review_sheet.js']
    moved = dict(files, **{'review_sheet.py': files['review_sheet.py'] + js[:1], 'review_sheet.js': js[1:]})
    assert rs._code_sha(moved) != base
    with pytest.raises(ValueError):
        rs._code_sha(dict(list(files.items())[:3]))


def test_verify_export_rejects_a_changed_rubric_or_item_list(tmp_path):
    """verify_export recomputes rubric.sha256 from rubric.text and, given the ids (and bind), items_sha256_16,
    n_items and bind_sha256_16; any mismatch is a ValueError. Kills: a check that trusts the stored hash."""
    page = sheet(bind='b')
    e = _export(tmp_path, page)
    ids = ['p:1.x', 7]
    rs.verify_export(e)
    rs.verify_export(e, ids=ids, bind='b')
    bad_text = dict(e, rubric=dict(e['rubric'], text=e['rubric']['text'].replace('level', 'flat')))
    bad_sha = dict(e, rubric=dict(e['rubric'], sha256='0' * 64))
    for bad, kw in ((bad_text, {}), (bad_sha, {}), (e, {'ids': ids + ['extra'], 'bind': 'b'}),
                    (e, {'ids': ids, 'bind': 'other'}), (e, {'bind': 'other'}), (e, {'ids': ids}), (dict(e, n_items=3), {'ids': ids, 'bind': 'b'}),
                    ({k: v for k, v in e.items() if k != 'rubric'}, {})):
        with pytest.raises(ValueError):
            rs.verify_export(bad, **kw)


def test_the_hashed_files_are_never_normalised():
    """builder.code_sha256_16 hashes the four files' bytes, so git must check them out as committed: a checkout that
    rewrote review_sheet.py to CRLF (core.autocrlf) would ship another hash for the same commit (review 1 S4)."""
    if not (REPO / '.git').exists():
        pytest.skip('not a git checkout')
    paths = ['sidewalk_panorama_tools/' + ('' if n == 'review_sheet.py' else '_review_sheet/') + n for n in rs.BUILDER_FILES]
    out = subprocess.run(['git', 'check-attr', 'text', '--'] + paths, cwd=REPO, capture_output=True, text=True,
                         check=True).stdout.splitlines()
    assert out == [f'{p}: text: unset' for p in paths]


def test_rubric_is_built_without_caller_changes():
    """A caller passing today's arguments gets the rubric, the count and the builder in its page: nothing new is
    required, and rubric_version defaults to null. A bad rubric_version is refused."""
    cfg = _cfg(sheet())
    f = cfg['exportFields']
    assert list(f) == ['export_version', 'rubric', 'bind_sha256_16', 'n_items', 'builder']
    assert f['rubric']['version'] is None and f['n_items'] == 2 and f['bind_sha256_16'] is None
    assert f['bind_sha256_16'] == cfg['bindSha']
    with pytest.raises(ValueError):
        sheet(rubric_version=['not', 'a', 'version'])
