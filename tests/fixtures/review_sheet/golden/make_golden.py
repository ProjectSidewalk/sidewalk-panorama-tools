"""Builds the golden review-sheet pages from sidewalk-auto-labeler's own files (sidewalk-panorama-tools#276).

The review-sheet module was moved here from sidewalk-auto-labeler at commit 43debb8. These pages are what THAT
module built, so tests/test_review_sheet_package.py can hold the moved copy to it byte for byte. They must be built
from the source repo's files, never from this repo's copy: a fixture built from the moved files cannot confirm
the move.

Usage (no checkout of the source repo is needed, and nothing touches the network):

    mkdir -p SRC/vendor
    for f in review_sheet.py review_sheet.js review_sheet_page.html vendor/PanoImageAdjustments.js; do
        git -C <sidewalk-auto-labeler clone> show 43debb8:scripts/$f > SRC/$f
    done
    python tests/fixtures/review_sheet/golden/make_golden.py SRC

It builds every sheet in inputs.json with SRC's review_sheet.py (which reads its page template and scripts from
SRC), writes <name>_43debb8.html beside this file, and writes SOURCE.json: the source repo and commit, and the git
blob id of each source file, which anyone can compare with `git ls-tree -r 43debb8 scripts/` in that repo or on
GitHub.
"""
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE_REPO = 'ProjectSidewalk/sidewalk-auto-labeler'
SOURCE_COMMIT = '43debb8eb07eedda7dca86bd8b68905f9b8c8a0e'
SOURCE_FILES = ('review_sheet.js', 'review_sheet.py', 'review_sheet_page.html', 'vendor/PanoImageAdjustments.js')


def git_blob_id(data):
    """The id git gives a file's bytes: sha1 of ``blob <length>\\0`` and the bytes.

        >>> git_blob_id(b'')
        'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391'
    """
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def build(src):
    src = Path(src).resolve()
    spec = importlib.util.spec_from_file_location('review_sheet_43debb8', src / 'review_sheet.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    inputs = json.loads((HERE / 'inputs.json').read_text(encoding='utf-8'))
    for name, kwargs in inputs.items():
        page = module.build_card_sheet(**kwargs)
        (HERE / f'{name}_43debb8.html').write_bytes(page.encode('utf-8'))
    source = {'repo': SOURCE_REPO, 'commit': SOURCE_COMMIT, 'path': 'scripts/',
              'blobs': {n: git_blob_id((src / n).read_bytes()) for n in SOURCE_FILES}}
    (HERE / 'SOURCE.json').write_text(json.dumps(source, indent=1) + '\n', encoding='utf-8', newline='\n')
    return source


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(json.dumps(build(sys.argv[1]), indent=1))
