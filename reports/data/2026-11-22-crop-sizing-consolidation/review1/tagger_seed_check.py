"""Review 1 of PR-B, nit 2: how much a three-word reading depends on the bootstrap seed. Recomputes, from the
committed tagger extract, the reading's cell (v2, window 70° and wider: fov90 − fov25 at seeds 86 and 87) and the
one contrast the reviewer flagged (fov25px122 − fov50 on all test rows) at the study's seed and at seeds 1 to 5,
B = 2000 each. Description only: the study's seed stays 1865, and no reading changes.

    python reports/data/2026-11-22-crop-sizing-consolidation/review1/tagger_seed_check.py

Output of the 2026-12-09 run: tagger_seed_check.out.txt beside this file.
"""
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, '..', '..', '..', '..'))
sys.path.insert(0, os.path.join(REPO, 'reports', 'scripts'))
import crop_sizing_consolidation as cs  # noqa: E402

data = cs.load_tagger(cs.TAGGER_DIR)
n = len(data['uids'])
rows = [{'city': c, 'pano_id': p} for c, p in zip(data['city'], data['pano_id'])]
v2 = cs.tagger_stratum_masks(cs.tagger_windows(data['test_cut'], 'v2'))
wide = v2['70_and_wider']
wide_tags, _ = cs.included_tags(data['Y'], wide, data['tags'])
every = np.ones(n, bool)
cells = (('v2, window >= 70 deg', wide, wide_tags, ('fov90_minus_fov25', 'fov90_s87_minus_fov25_s87')),
         ('all test rows', every, list(data['tags']), ('fov25px122_minus_fov50',)))
for seed in (cs.TAGGER_BOOT_SEED, 1, 2, 3, 4, 5):
    W = cs.pano_bootstrap_weights(rows, cs.N_BOOT, seed)
    for label, mask, tags, names in cells:
        contrasts = tuple(c for c in cs.TAGGER_CONTRASTS if c[0] in names)
        arms = sorted({a for _, x, y in contrasts for a in (x, y)})
        cell = cs.tagger_cell(data, mask, W, tags, contrasts=contrasts, arms=arms)
        for name in names:
            e = cell['contrasts'][name]['mAP']
            print('seed %4d  %-20s %-26s %+.4f [%+.4f, %+.4f] %s' % (
                seed, label, name, e['point'], e['interval'][0], e['interval'][1], e['reading']), flush=True)
