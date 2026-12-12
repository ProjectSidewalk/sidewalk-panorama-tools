"""The tagger re-analysis as first written (commit 7376388: AP on a replicates x rows float matrix, every
threshold visited) against the current code (rows x replicates, only thresholds holding a positive): every number
of the tagger blocks, at the full 2,000 replicates, agrees to 1e-12. The rewrite took the run from 3m44s to 32s.

    python reports/data/2026-11-22-crop-sizing-consolidation/mutation_check/tagger_fast_ap_check.py .

Output of the 2026-12-08 run: tagger_fast_ap_check.out.txt beside this file.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile

WT = os.path.abspath(sys.argv[1])
FIRST = '7376388'
OLD = os.path.join(tempfile.mkdtemp(prefix='tagger-ap-'), 'crop_sizing_consolidation_first.py')
with open(OLD, 'wb') as f:
    f.write(subprocess.run(['git', 'show', FIRST + ':reports/scripts/crop_sizing_consolidation.py'], cwd=WT,
                           check=True, capture_output=True).stdout)
sys.path.insert(0, WT)
sys.path.insert(0, os.path.join(WT, 'reports', 'scripts'))
import crop_sizing_consolidation as new  # noqa: E402

spec = importlib.util.spec_from_file_location('old_cs', OLD)
old = importlib.util.module_from_spec(spec)
old.__dict__['__file__'] = os.path.join(WT, 'reports', 'scripts', 'crop_sizing_consolidation.py')
spec.loader.exec_module(old)
a = new.tagger_block(new.TAGGER_DIR)
old.load_tagger = new.load_tagger  # the first loader walked the arms in the file's sorted order
b = old.tagger_block(new.TAGGER_DIR)
worst = [0.0, '']


def cmp(x, y, path):
    if isinstance(x, dict):
        assert set(x) == set(y), (path, set(x) ^ set(y))
        for k in x:
            cmp(x[k], y[k], path + '.' + k)
    elif isinstance(x, list):
        assert len(x) == len(y), path
        for i, (p, q) in enumerate(zip(x, y)):
            cmp(p, q, '%s[%d]' % (path, i))
    elif isinstance(x, float) and isinstance(y, float):
        d = abs(x - y)
        if d > worst[0]:
            worst[:] = [d, path]
        assert d <= 1e-12, (path, x, y)
    else:
        assert x == y, (path, x, y)


cmp(a, b, '')
print('identical to 1e-12; largest difference %.3g at %s' % tuple(worst))
