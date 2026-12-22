"""The review-sheet module as package data (#276): moved from sidewalk-auto-labeler at 43debb8, byte for byte.

Three checks, each closing a way the move could go wrong without any other test noticing:

* the asset still shipped unchanged, the vendored script, is the source commit's file (its git blob id, pinned here
  as a literal, so a fixture rebuilt from the moved files cannot confirm itself);
* a page built here equals, byte for byte, the page the source module built from the same inputs
  (tests/fixtures/review_sheet/golden/, made by make_golden.py from the source repo's own files), everywhere
  but the module's own script, which has changed since (golden_compare.py: template, cards, the vendored script,
  and every config key the source page had, with its value);
* every asset is matched by a ``package-data`` glob, so the wheel carries it. The CI wheel step is the real check
  (it builds the golden pages from an installed wheel and runs the same comparison); this one fails sooner.
"""
import fnmatch
import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

from sidewalk_panorama_tools import review_sheet as rs

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / 'sidewalk_panorama_tools'
ASSETS = PACKAGE / '_review_sheet'
GOLDEN = REPO / 'tests' / 'fixtures' / 'review_sheet' / 'golden'

# git blob ids of sidewalk-auto-labeler 43debb8's scripts/<name> (`git ls-tree -r 43debb8 scripts/`).
SOURCE_COMMIT = '43debb8eb07eedda7dca86bd8b68905f9b8c8a0e'
SOURCE_BLOBS = {
    'review_sheet.js': 'c08ba4466cc3954c7e026df86e6ed8b7412ce999',
    'review_sheet.py': 'bf5adee1f5f64a01ad923c8fbc22f46d0c80a27e',
    'review_sheet_page.html': '24cde439b2072418fa6d2d076c9eca656b2423ca',
    'vendor/PanoImageAdjustments.js': '09a3c55bbbc960af6cf0126acd81d72ec7186b75',
}
# The assets still shipped unchanged. review_sheet.py is not among them: it reads its assets as package data and
# lost its vendor command, so its own blob differs; the golden pages are what hold its behaviour. Nor is
# review_sheet.js since commit 2 of #276 (timing), nor the template since commit 4 (the Back button and the lockout
# cue): the golden pages, with golden_compare.EDITS, hold everything outside the module script.
SHIPPED_UNCHANGED = ('vendor/PanoImageAdjustments.js',)


def git_blob_id(data):
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


@pytest.mark.parametrize('name', SHIPPED_UNCHANGED)
def test_assets_are_the_43debb8_blobs(name):
    data = (ASSETS / name).read_bytes()
    assert git_blob_id(data) == SOURCE_BLOBS[name], (
        f'_review_sheet/{name} is not sidewalk-auto-labeler {SOURCE_COMMIT[:7]}:scripts/{name}. Check line endings '
        '(.gitattributes keeps git from normalising it), or, if it was changed on purpose, narrow this pin.')


def test_the_golden_pages_say_where_they_came_from():
    source = json.loads((GOLDEN / 'SOURCE.json').read_text(encoding='utf-8'))
    assert (source['repo'], source['commit']) == ('ProjectSidewalk/sidewalk-auto-labeler', SOURCE_COMMIT)
    assert source['blobs'] == SOURCE_BLOBS


def _inputs():
    return json.loads((GOLDEN / 'inputs.json').read_text(encoding='utf-8'))


def _golden_compare():
    spec = importlib.util.spec_from_file_location('golden_compare', GOLDEN / 'golden_compare.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('name', ['plain', 'full'])
def test_page_outside_module_script_matches_43debb8(name):
    page = rs.build_card_sheet(**_inputs()[name])
    want = (GOLDEN / f'{name}_43debb8.html').read_bytes().decode('utf-8')
    assert _golden_compare().check(page, want) == []


def test_the_golden_comparison_sees_a_change_outside_the_module_script():
    """The comparison is only evidence if it can fail: a changed card, a changed config value, a new config key
    and a changed vendored script are each reported; the module script alone is not."""
    gc = _golden_compare()
    want = (GOLDEN / 'plain_43debb8.html').read_bytes().decode('utf-8')
    frame, config = gc.parts(want)
    module = want.split('<script>\n')[2].split('</script>')[0]
    check = lambda page, added=(): gc.check(page, want, added, ())                        # noqa: E731
    assert check(want.replace(module, '/* any module */\n')) == []
    assert check(want.replace('Card 1</h2>', 'Card one</h2>'))
    assert check(want.replace('"panoDir": "pano"', '"panoDir": "x"'))
    assert check(want.replace('"panoDir": "pano"', '"panoDir": "pano", "extra": 1'))
    cfg = gc.parts(want, raw=True)[1]
    assert check(want.replace(cfg, cfg[:-1] + ', "extra": 1}'), ('extra',)) == []          # declared, appended
    assert check(want.replace('"panoDir": "pano"', '"panoDir": "pano", "extra": 1'), ('extra',))   # not appended
    assert check(want.replace('class PanoImageAdjustments', 'class PanoImageAdjustment'))
    # the config's text, not only its parsed value: key order and escaping are held to the golden bytes
    reordered = json.dumps(dict(reversed(list(json.loads(cfg).items()))), ensure_ascii=True).replace('<', '\\u003c')
    assert check(want.replace(cfg, reordered)) == ['the config text is not the golden config text with keys appended']
    assert check(want.replace(cfg, cfg.replace('\\u003c', '<')))
    assert config['sheet'] == 'tilt_check' and '__MODULE_SCRIPT__' in frame


def test_the_full_golden_input_reaches_every_feature():
    """The full page is only evidence for what it exercises: hold it to the features the plan names."""
    full = _inputs()['full']
    cards = full['cards']
    views = [v for c in cards for v in c.get('views', [])]
    assert any(v.get('marks') for v in views) and any(v.get('pins') for v in views)
    assert any(c.get('aside_html') for c in cards) and any(c.get('notice') for c in cards)
    assert any(str(x.get('img', '')).startswith('data:') for x in cards + views)
    assert any(len(v) == 3 for v in full['verdicts'])                                       # a hint
    for k in ('reference_html', 'verdict_aliases', 'bind', 'export_meta', 'legacy_import', 'look_on_demand'):
        assert full.get(k), k


def _package_data_globs():
    """`[tool.setuptools.package-data]`'s list for the package, read by regex: the package job runs Python 3.10,
    which has no tomllib."""
    text = (REPO / 'pyproject.toml').read_text(encoding='utf-8')
    section = re.search(r'^\[tool\.setuptools\.package-data\]\n(.*?)(?=^\[|\Z)', text, re.M | re.S)
    assert section, 'pyproject.toml has no [tool.setuptools.package-data] table'
    m = re.search(r'^sidewalk_panorama_tools\s*=\s*\[(.*?)\]', section.group(1), re.M | re.S)
    assert m, 'no package-data entry for sidewalk_panorama_tools'
    return re.findall(r'"([^"]+)"', m.group(1))


def test_every_asset_matches_a_package_data_glob():
    globs = _package_data_globs()
    files = sorted(p.relative_to(PACKAGE).as_posix() for p in ASSETS.rglob('*') if p.is_file()
                   and '__pycache__' not in p.parts)
    assert files, 'no review-sheet assets found'
    # setuptools' package-data globs do not cross a '/', and neither does this match.
    unmatched = [f for f in files if not any(fnmatch.fnmatchcase(f, g) and f.count('/') == g.count('/')
                                             for g in globs)]
    assert not unmatched, f'not in any package-data glob, so missing from the wheel: {unmatched}'
    assert not (ASSETS / '__init__.py').exists()          # data, not a package


def test_assets_load_through_the_package():
    """_asset reads package data, not a path beside a checkout's scripts/."""
    assert rs._asset('review_sheet_page.html') == (ASSETS / 'review_sheet_page.html').read_text(encoding='utf-8')
    assert rs._asset('vendor', 'PanoImageAdjustments.js').startswith('// Vendored unchanged from')
    assert not hasattr(rs, 'vendor') and not hasattr(rs, 'main')


def test_ci_installs_node_and_builds_the_golden_pages_from_the_wheel():
    """Every job that runs the review-sheet tests has node (they fail under CI without it); the package job runs
    them on its older Python, and its wheel step builds the golden pages from the installed wheel."""
    from test_constraints import GATED_WORKFLOW, LATEST_WORKFLOW, _job_lines
    for path, job in ((GATED_WORKFLOW, 'pytest'), (GATED_WORKFLOW, 'package'), (LATEST_WORKFLOW, 'pytest-latest')):
        assert any(line.strip() == '- uses: actions/setup-node@v4' for line in _job_lines(path, job)), job
    package = [line for line in _job_lines(GATED_WORKFLOW, 'package') if not line.lstrip().startswith('#')]
    runs = [line for line in package if 'python -m pytest' in line]
    for test in sorted(p.name for p in (REPO / 'tests').glob('test_review_sheet*.py')):
        assert any(f'tests/{test}' in line for line in runs), f'the package job does not run {test}'
    assert any('tests/fixtures/review_sheet/golden' in line for line in package)
    assert any(line.strip() == 'problems = golden_compare.check(page, want)' for line in package)
