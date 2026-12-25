"""Build vendor_manifest.json: what upstream's Depth Anything V2 metric subtree is, byte for byte (#222 step 3).

tests/test_mono_depth.py (test 8) and the CI wheel step hash the vendored copy in
sidewalk_panorama_tools/_vendor/depth_anything_v2/ against this manifest. It is built from upstream's own files,
never from the vendored copy, so a copy that drifted cannot vouch for itself.

Usage, from the repo root (Python 3.9+, standard library only)::

    git clone https://github.com/DepthAnything/Depth-Anything-V2 <upstream>
    git -C <upstream> checkout a561b849ebae10a6f5ef49e26c83cbbcd36c71bf
    python tests/fixtures/mono_depth/build_vendor_manifest.py <upstream>

Each entry carries the file's size, its sha256 and its git blob id. The blob id is what GitHub's tree API lists for
the commit (``gh api repos/DepthAnything/Depth-Anything-V2/git/trees/<commit>?recursive=1``), so the manifest can be
checked against upstream without a clone. The script refuses a checkout that is not at the pinned commit when git
can tell, and writes nothing if a file is missing.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys

COMMIT = 'a561b849ebae10a6f5ef49e26c83cbbcd36c71bf'
REPO = 'https://github.com/DepthAnything/Depth-Anything-V2'
SUBTREE = 'metric_depth/depth_anything_v2'
NOTICE = 'LICENSE'          # upstream's notice file, at its repo root; shipped beside the vendored files
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'vendor_manifest.json')


def describe(data):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
            'git_blob': hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()}


def read(path):
    with open(path, 'rb') as f:
        return f.read()


def build(upstream):
    root = os.path.join(upstream, *SUBTREE.split('/'))
    files = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != '__pycache__')
        for name in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, '/')
            files[rel] = describe(read(os.path.join(dirpath, name)))
    notice = dict(describe(read(os.path.join(upstream, NOTICE))), upstream_path=NOTICE, vendored_as=NOTICE)
    return {
        'what': 'Depth Anything V2 metric_depth/depth_anything_v2 at the pinned commit, vendored verbatim into '
                'sidewalk_panorama_tools/_vendor/depth_anything_v2/ (#222 step 3). Built by build_vendor_manifest.py '
                'from an upstream checkout; tests/test_mono_depth.py checks the vendored copy against it.',
        'repo': REPO, 'commit': COMMIT, 'subtree': SUBTREE,
        'files': dict(sorted(files.items())), 'notice': notice,
    }


def checkout_commit(upstream):
    try:
        r = subprocess.run(['git', '-C', upstream, 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return r.stdout.strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('upstream', help='a Depth-Anything-V2 checkout (or a copy of its files) at %s' % COMMIT)
    parser.add_argument('-o', '--out', default=OUT)
    args = parser.parse_args(argv)
    head = checkout_commit(args.upstream)
    if head is not None and head != COMMIT:
        sys.exit('%s is at %s, not %s' % (args.upstream, head, COMMIT))
    manifest = build(args.upstream)
    if not manifest['files']:
        sys.exit('no files under %s' % os.path.join(args.upstream, SUBTREE))
    with open(args.out, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(manifest, f, indent=2)
        f.write('\n')
    print('%d files, notice %s, to %s' % (len(manifest['files']), NOTICE, args.out))


if __name__ == '__main__':
    main()
