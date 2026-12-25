"""J5 (#270 PR A): the image_tilt port re-run over the study's 100-card tilt sheet and scored against the rater's
verdicts.

The study (sidewalk-auto-labeler PR 226, ``docs/image-tilt-study.md`` sections 6.1 and 8) stored one GeoCalib
estimate per card. They were computed after the cards were rated, by code frozen before the ratings were exported; the
ratings were never an input to them (the report's J5 section has the times). At its best threshold, tilted when the
tilt exceeds 7.73 degrees, the study flagged 5 of the 5 cards the rater called tilted and left 90 of the 92 called fine.
The port passes J5 when it gives the same counts on the same cards. The per-card difference from the stored estimates is
reported but not gated on: the study's own code, re-run on the same GPU, moved by up to 0.23 degrees.

Two steps:

``estimate`` decodes each card (``pano/<pano_id>.js``, a base64 JPEG inside a JavaScript wrapper, read the way the
study's ``load_equirect`` reads it). It checks every card's ``.js`` file and JPEG bytes against ``panos_sha256.csv``
before the model sees any of them, and each card's size as it is decoded, then runs :class:`TiltEstimator` on each one
and writes one CSV row per card plus a run record (JSON; it does not name this repo's commit). It needs the ``[tilt]``
extra, GeoCalib and the 100 cards, which are not published, and it never writes in the panorama directory::

    python reports/scripts/image_tilt_j5_rescore.py estimate --pano-dir <dir of <pano_id>.js> \\
        --sha256 reports/data/2026-12-13-image-tilt-j5/panos_sha256.csv \\
        --out reports/data/2026-12-13-image-tilt-j5/port-estimates.csv \\
        --run-record reports/data/2026-12-13-image-tilt-j5/run.json --device cuda

``score`` needs numpy only. It joins the port's rows with the study's stored GeoCalib estimates and the verdicts
(cards with no verdict, or ``cant_tell``, are listed but not counted) and writes the summary the report quotes::

    python reports/scripts/image_tilt_j5_rescore.py score \\
        --port reports/data/2026-12-13-image-tilt-j5/port-estimates.csv \\
        --study reports/data/2026-12-13-image-tilt-j5/estimates_2026-12-12.csv \\
        --verdicts reports/data/2026-12-13-image-tilt-j5/verdicts_jonf_2026-12-12.json \\
        --out reports/data/2026-12-13-image-tilt-j5/score.json

``repeat`` (added 2026-12-15) also needs numpy only. It sets a fresh run of the study's own ``estimate`` command on
the same cards beside the stored estimates and the port's, to see whether the port's difference from the stored
estimates is larger than the study's difference from itself::

    python reports/scripts/image_tilt_j5_rescore.py repeat \\
        --port reports/data/2026-12-13-image-tilt-j5/port-estimates.csv \\
        --study reports/data/2026-12-13-image-tilt-j5/estimates_2026-12-12.csv \\
        --rerun reports/data/2026-12-13-image-tilt-j5/study-rerun-estimates_2026-12-15.csv \\
        --verdicts reports/data/2026-12-13-image-tilt-j5/verdicts_jonf_2026-12-12.json \\
        --out reports/data/2026-12-13-image-tilt-j5/study-rerun-score.json
"""

import argparse
import base64
import csv
import hashlib
import io
import json
import math
import os
import platform
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
for p in (HERE, REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from studyfmt import fmt, num  # noqa: E402

THRESHOLD_DEG = 7.73        # the study's best threshold for GeoCalib (section 8): tilted when tilt > this
STUDY_TOLERANCE_DEG = 0.102  # the opt-in real-model test's tolerance, for context only (not a gate)
STUDY_REPEAT_DEG = 0.23     # the study's own re-run spread against its stored values (section 6.1)
SECTION_8 = {'tilted_flagged': 5, 'tilted_n': 5, 'fine_left': 90, 'fine_n': 92}
PORT_FIELDS = ['pano_id', 'tilt_deg', 'direction_deg', 'sigma_deg', 'views_used', 'search_frame_tilt',
               'search_frame_direction', 'pass1_tilt_deg', 'failures', 'seconds', 'rgb_sha256', 'error']


class CardMismatch(ValueError):
    """A card that is not the one ``panos_sha256.csv`` names."""


def read_sha256(path):
    """``{pano_id: {'width', 'height', 'jpeg_sha256', 'js_sha256'}}`` from ``panos_sha256.csv``."""
    out = {}
    with open(path, newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            pid = row['pano_id']
            if pid in out:
                raise ValueError('%s lists %s twice' % (path, pid))
            out[pid] = {'width': int(row['width']), 'height': int(row['height']),
                        'jpeg_sha256': row['jpeg_sha256'], 'js_sha256': row['js_sha256']}
    return out


def card_jpeg(js_path, expect):
    """The JPEG bytes of one card, after checking the ``.js`` file's and the JPEG's sha256 against ``expect`` (a
    :func:`read_sha256` row). Parsed as the study's ``load_equirect`` parses it: the text after ``base64,`` up to the
    next double quote. Raises :class:`CardMismatch`."""
    with open(js_path, 'rb') as f:
        raw = f.read()
    if hashlib.sha256(raw).hexdigest() != expect['js_sha256']:
        raise CardMismatch('%s: the .js file is not the one panos_sha256.csv names' % js_path)
    text = raw.decode('ascii')
    if 'base64,' not in text:
        raise CardMismatch('%s: no base64 payload' % js_path)
    jpeg = base64.b64decode(text.split('base64,', 1)[1].split('"', 1)[0])
    if hashlib.sha256(jpeg).hexdigest() != expect['jpeg_sha256']:
        raise CardMismatch('%s: the JPEG is not the one panos_sha256.csv names' % js_path)
    return jpeg


def decode_card(jpeg, expect):
    """H x W x 3 uint8 RGB, as ``load_equirect`` returns it (PIL, ``convert('RGB')``); the size must match."""
    from PIL import Image
    eq = np.asarray(Image.open(io.BytesIO(jpeg)).convert('RGB'))
    if eq.shape != (expect['height'], expect['width'], 3):
        raise CardMismatch('decoded %r, expected %d x %d' % (eq.shape, expect['width'], expect['height']))
    return eq


def check_cards(pano_dir, sha):
    """Every card's JPEG bytes, keyed on pano_id, all checked before any is used; a missing or extra card, or a hash
    that does not match, raises before the model runs. The size is checked later, by :func:`decode_card`."""
    present = sorted(n[:-3] for n in os.listdir(pano_dir) if n.endswith('.js'))
    if sorted(sha) != present:
        raise CardMismatch('the cards in %s are not the ones panos_sha256.csv lists (missing %s, extra %s)'
                           % (pano_dir, sorted(set(sha) - set(present))[:5], sorted(set(present) - set(sha))[:5]))
    return {pid: card_jpeg(os.path.join(pano_dir, pid + '.js'), sha[pid]) for pid in sorted(sha)}


def _inside(path, directory):
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    try:
        return os.path.commonpath([path, directory]) == directory
    except ValueError:          # different drives (Windows): not inside
        return False


def estimate_row(pid, est, seconds, rgb_sha256=''):
    """One CSV row for an estimate (a :class:`TiltEstimate`); ``rgb_sha256`` is the decoded pixels' hash, so a
    JPEG decoder that decodes differently shows up."""
    failures = ';'.join('%s=%d' % (k, v) for k, v in sorted(est.failures.items()) if v)
    return {'pano_id': pid, 'tilt_deg': '%.6f' % est.tilt_deg, 'direction_deg': '%.6f' % est.direction_deg,
            'sigma_deg': '%.6f' % est.sigma_deg, 'views_used': est.views_used,
            'search_frame_tilt': '%g' % est.search_frame[0], 'search_frame_direction': '%g' % est.search_frame[1],
            'pass1_tilt_deg': '%.6f' % _tilt_of(est.pass1_up_rfu), 'failures': failures,
            'seconds': '%.2f' % seconds, 'rgb_sha256': rgb_sha256, 'error': ''}


def _tilt_of(up_rfu):
    from sidewalk_panorama_tools import image_tilt
    return image_tilt.tilt_and_direction(np.asarray(up_rfu, float))[0]


def run_estimates(pano_dir, sha_path, out, run_record, device):
    from sidewalk_panorama_tools import image_tilt
    for p in (out, run_record):
        if _inside(p, pano_dir):
            raise SystemExit('refusing to write %s inside the panorama directory' % p)
    sha = read_sha256(sha_path)
    jpegs = check_cards(pano_dir, sha)
    print('checked %d cards against %s' % (len(jpegs), os.path.basename(sha_path)), flush=True)
    t0 = time.monotonic()
    estimator = image_tilt.TiltEstimator(device=device)
    load_s = time.monotonic() - t0
    rows = []
    for i, pid in enumerate(sorted(jpegs)):
        eq = decode_card(jpegs[pid], sha[pid])
        rgb = hashlib.sha256(np.ascontiguousarray(eq).tobytes()).hexdigest()
        t = time.monotonic()
        try:
            est = estimator.estimate(eq)
        except image_tilt.TiltEstimationError as e:
            rows.append(dict({k: '' for k in PORT_FIELDS}, pano_id=pid, seconds='%.2f' % (time.monotonic() - t),
                             rgb_sha256=rgb, error='%s: %s' % (type(e).__name__, e)))
            print('%3d %s no estimate: %s' % (i + 1, pid, e), flush=True)
            continue
        rows.append(estimate_row(pid, est, time.monotonic() - t, rgb))
        print('%3d %s tilt %.3f in %.1f s' % (i + 1, pid, est.tilt_deg, time.monotonic() - t), flush=True)
    with open(out, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=PORT_FIELDS, lineterminator='\n')
        w.writeheader()
        w.writerows(rows)
    import PIL
    import torch
    record = {
        'cards': len(rows), 'device': str(estimator.device),
        'gpu': torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
        'model': estimator.model_record, 'python': platform.python_version(),
        'numpy': np.__version__, 'pillow': PIL.__version__, 'model_load_seconds': round(load_s, 2),
        'estimate_seconds': round(sum(float(r['seconds']) for r in rows), 2),
        'pano_dir_basename': os.path.basename(os.path.normpath(pano_dir)),
        'sha256_file': os.path.basename(sha_path),
    }
    with open(run_record, 'w', encoding='utf-8') as f:
        json.dump(record, f, indent=1, sort_keys=True, allow_nan=False)
        f.write('\n')
    print('wrote %d rows' % len(rows))


# ---------------------------------------------------------------------------------------------------------------------
# Scoring (numpy only)
# ---------------------------------------------------------------------------------------------------------------------

def read_port(path):
    """``{pano_id: row}`` of the port's CSV, tilt and direction as floats (None where the card had no estimate)."""
    out = {}
    with open(path, newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            if row['pano_id'] in out:
                raise ValueError('%s lists %s twice' % (path, row['pano_id']))
            for k in ('tilt_deg', 'direction_deg', 'sigma_deg'):
                row[k] = float(row[k]) if row[k] != '' else None
            out[row['pano_id']] = row
    return out


def read_study(path, estimator='geocalib'):
    """``{pano_id: {'tilt_deg', 'direction'}}`` of one estimator's rows in the study's stored estimates."""
    out = {}
    with open(path, newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            if row['estimator'] != estimator:
                continue
            if row['pano_id'] in out:
                raise ValueError('%s lists %s twice for %s' % (path, row['pano_id'], estimator))
            out[row['pano_id']] = {'tilt_deg': float(row['tilt_deg']) if row['tilt_deg'] else None,
                                   'direction': float(row['direction']) if row['direction'] else None}
    return out


def up_from(tilt_deg, direction_deg):
    """The unit up at ``tilt_deg`` from level toward bearing ``direction_deg`` (the study's and the port's shared
    convention, frame right-forward-up)."""
    t, d = math.radians(tilt_deg), math.radians(direction_deg)
    return np.array([math.sin(t) * math.sin(d), math.sin(t) * math.cos(d), math.cos(t)])


def angle_deg(a, b):
    return math.degrees(math.acos(max(-1.0, min(1.0, float(np.dot(a, b))))))


def _stats(values):
    if not values:
        return {'n': 0, 'median': None, 'p90': None, 'max': None, 'mean': None}
    v = np.sort(np.asarray(values, float))
    return {'n': len(v), 'median': num(np.median(v)), 'p90': num(np.percentile(v, 90)), 'max': num(v[-1]),
            'mean': num(np.mean(v))}


def score(port, study, verdicts, threshold=THRESHOLD_DEG):
    """The J5 summary: the section 8 counts for the port and, on the same cards, for the study's stored estimates;
    the per-card difference between the two; every card whose call at ``threshold`` differs; each side's lowest tilt
    on a card the rater called tilted and four highest on cards called fine (``margins``: where a threshold could
    fall); and the cards the port could not estimate. A card is called tilted when its tilt exceeds ``threshold``; a card with no estimate is
    called fine (it cannot be flagged) and listed under ``no_estimate``.

    >>> s = score({'a': {'tilt_deg': 9.0, 'direction_deg': 10.0}}, {'a': {'tilt_deg': 8.0, 'direction': 10.0}},
    ...           {'a': 'tilted'})
    >>> s['port']['tilted_flagged'], s['flips'], s['diff']['tilt_abs']['max']
    (1, [], 1.0)
    """
    if set(port) != set(study):
        raise ValueError('the port and the study estimate different cards: %s'
                         % sorted(set(port) ^ set(study))[:5])
    rows, flips, no_est, diffs_tilt, diffs_up, signed = [], [], [], [], [], []
    counts = {who: {'tilted_flagged': 0, 'tilted_n': 0, 'fine_left': 0, 'fine_n': 0, 'cant_tell_flagged': 0,
                    'cant_tell_n': 0, 'unrated': 0} for who in ('port', 'study')}
    for pid in sorted(port):
        v = verdicts.get(pid)
        p, s = port[pid], study[pid]
        pt, st = p['tilt_deg'], s['tilt_deg']
        calls = {}
        for who, t in (('port', pt), ('study', st)):
            flagged = t is not None and t > threshold
            calls[who] = flagged
            c = counts[who]
            if v == 'tilted':
                c['tilted_n'] += 1
                c['tilted_flagged'] += flagged
            elif v == 'fine':
                c['fine_n'] += 1
                c['fine_left'] += not flagged
            elif v == 'cant_tell':
                c['cant_tell_n'] += 1
                c['cant_tell_flagged'] += flagged
            else:
                c['unrated'] += 1
        if pt is None:
            no_est.append({'pano_id': pid, 'verdict': v, 'error': p.get('error', '')})
        if pt is not None and st is not None:
            diffs_tilt.append(abs(pt - st))
            signed.append(pt - st)
            d_up = angle_deg(up_from(pt, p['direction_deg']), up_from(st, s['direction']))
            diffs_up.append(d_up)
            rows.append((abs(pt - st), pid))
        if calls['port'] != calls['study']:
            flips.append({'pano_id': pid, 'verdict': v, 'study_tilt_deg': st, 'port_tilt_deg': pt,
                          'study_from_threshold_deg': num(st - threshold) if st is not None else None,
                          'port_from_threshold_deg': num(pt - threshold) if pt is not None else None})
    rows.sort(reverse=True)
    margins = {}
    for who, src in (('port', port), ('study', study)):
        tilted = sorted(src[k]['tilt_deg'] for k in src if verdicts.get(k) == 'tilted' and src[k]['tilt_deg'] is not None)
        fine = sorted(src[k]['tilt_deg'] for k in src if verdicts.get(k) == 'fine' and src[k]['tilt_deg'] is not None)
        margins[who] = {'tilted_min_deg': tilted[0] if tilted else None, 'fine_largest_deg': fine[-4:][::-1]}
    near = sorted(({'pano_id': pid, 'verdict': verdicts.get(pid), 'study_tilt_deg': study[pid]['tilt_deg'],
                    'port_tilt_deg': port[pid]['tilt_deg']}
                   for pid in port if study[pid]['tilt_deg'] is not None
                   and abs(study[pid]['tilt_deg'] - threshold) < 1.0),
                  key=lambda r: abs(r['study_tilt_deg'] - threshold))
    return {
        'threshold_deg': threshold,
        'cards': len(port),
        'section_8': dict(SECTION_8),
        'port': counts['port'],
        'study': counts['study'],
        'port_matches_section_8': all(counts['port'][k] == SECTION_8[k] for k in SECTION_8),
        'study_matches_section_8': all(counts['study'][k] == SECTION_8[k] for k in SECTION_8),
        'diff': {'tilt_abs': _stats(diffs_tilt), 'tilt_signed_mean': num(np.mean(signed)) if signed else None,
                 'up_angle': _stats(diffs_up),
                 'over_study_tolerance': sum(d > STUDY_TOLERANCE_DEG for d in diffs_tilt),
                 'over_study_repeat': sum(d > STUDY_REPEAT_DEG for d in diffs_tilt),
                 'largest': [{'pano_id': pid, 'tilt_abs_deg': num(d), 'verdict': verdicts.get(pid),
                              'study_tilt_deg': study[pid]['tilt_deg'], 'port_tilt_deg': port[pid]['tilt_deg']}
                             for d, pid in rows[:5]]},
        'flips': flips,
        'margins': margins,
        'near_threshold': near,
        'no_estimate': no_est,
        'port_failures': sorted({pid: port[pid].get('failures', '') for pid in port
                                 if port[pid].get('failures')}.items()),
    }


def report_numbers(summary):
    """The fragments of ``reports/2026-12-12-image-tilt-port-parity.md``'s J5 section that come from the summary,
    each with enough context that an off-by-one digit is not found."""
    p, s, d = summary['port'], summary['study'], summary['diff']
    out = {
        'port tilted': 'port flags %d of %d' % (p['tilted_flagged'], p['tilted_n']),
        'port fine': 'leaves %d of %d' % (p['fine_left'], p['fine_n']),
        'study tilted': 'sealed estimates flag %d of %d' % (s['tilted_flagged'], s['tilted_n']),
        'study fine': 'and leave %d of %d' % (s['fine_left'], s['fine_n']),
        'cards': '%d cards' % summary['cards'],
        'tilt median': 'median %s' % fmt(d['tilt_abs']['median'], '.3f'),
        'tilt p90': 'p90 %s' % fmt(d['tilt_abs']['p90'], '.3f'),
        'tilt max': 'max %s' % fmt(d['tilt_abs']['max'], '.3f'),
        'up median': 'up-vector angle: median %s' % fmt(d['up_angle']['median'], '.3f'),
        'up p90': 'up-vector p90 %s' % fmt(d['up_angle']['p90'], '.3f'),
        'up max': 'up-vector max %s' % fmt(d['up_angle']['max'], '.3f'),
        'over tolerance': '%d cards differ by more than 0.102' % d['over_study_tolerance'],
        'over repeat': '%d by more than 0.23' % d['over_study_repeat'],
        'signed mean': 'signed mean %s' % fmt(d['tilt_signed_mean'], '+.3f'),
        'flips': 'cards whose call flips: %d' % len(summary['flips']),
        'no estimate': '%d without an estimate' % len(summary['no_estimate']),
    }
    for who in ('port', 'study'):
        m = summary['margins'][who]
        out['margin ' + who] = '| %s | %s | %s |' % (who, fmt(m['tilted_min_deg'], '.3f'),
                                                     ', '.join('%.3f' % t for t in m['fine_largest_deg']))
    for r in d['largest'][:3]:
        out['largest ' + r['pano_id']] = '| %s | %s | %.3f | %.3f | %.3f |' % (
            r['pano_id'], r['verdict'], r['study_tilt_deg'], r['port_tilt_deg'], r['tilt_abs_deg'])
    for r in summary['flips']:
        out['flip ' + r['pano_id']] = '| %s | %s | %s | %s |' % (
            r['pano_id'], r['verdict'], fmt(r['study_tilt_deg'], '.3f'), fmt(r['port_tilt_deg'], '.3f'))
    for r in summary['near_threshold']:
        out['near ' + r['pano_id']] = '| %s | %s | %.3f | %s |' % (
            r['pano_id'], r['verdict'], r['study_tilt_deg'], fmt(r['port_tilt_deg'], '.3f'))
    return out


def read_study_as_port(path, estimator='geocalib'):
    """One estimator's rows of a study estimates CSV (``pano_id,estimator,tilt_deg,direction,confidence``) in
    :func:`read_port`'s shape, so :func:`score` can score a fresh run of the study's own code as the candidate."""
    return {pid: {'tilt_deg': r['tilt_deg'], 'direction_deg': r['direction']}
            for pid, r in read_study(path, estimator).items()}


REPEAT_GAPS = (('rerun_vs_stored', 'study re-run vs stored'), ('port_vs_stored', 'port vs stored'),
               ('port_vs_rerun', 'port vs study re-run'))


def repeat(port, stored, rerun, verdicts, threshold=THRESHOLD_DEG):
    """The study's own code, run once more on the same cards, against its stored estimates and against the port.

    The question it answers: is the port's per-card difference from the stored estimates larger than the study's
    difference from itself? ``port`` and ``rerun`` are in :func:`read_port`'s shape, ``stored`` in :func:`read_study`'s.
    Returns the section 8 counts for the re-run at ``threshold``, the three pairwise tilt gaps (each with
    ``over_study_repeat``, the cards past the 0.23 degrees the study quoted), and one row per card that is a flip for
    either the re-run or the port, or one of the port's three largest differences from the stored estimates.

    >>> s = repeat({'a': {'tilt_deg': 7.8, 'direction_deg': 0.0}}, {'a': {'tilt_deg': 7.73, 'direction': 0.0}},
    ...            {'a': {'tilt_deg': 7.85, 'direction_deg': 0.0}}, {'a': 'fine'})
    >>> s['rerun']['fine_left'], [r['pano_id'] for r in s['cards']]
    (0, ['a'])
    """
    if not set(port) == set(stored) == set(rerun):
        raise ValueError('the port, the stored estimates and the re-run cover different cards')
    rerun_as_study = {pid: {'tilt_deg': r['tilt_deg'], 'direction': r['direction_deg']} for pid, r in rerun.items()}
    runs = {'rerun_vs_stored': score(rerun, stored, verdicts, threshold),
            'port_vs_stored': score(port, stored, verdicts, threshold),
            'port_vs_rerun': score(port, rerun_as_study, verdicts, threshold)}
    gaps = {k: {'tilt_abs': s['diff']['tilt_abs'], 'over_study_repeat': s['diff']['over_study_repeat']}
            for k, s in runs.items()}
    picked = ({f['pano_id'] for f in runs['rerun_vs_stored']['flips']}
              | {f['pano_id'] for f in runs['port_vs_stored']['flips']}
              | {r['pano_id'] for r in runs['port_vs_stored']['diff']['largest'][:3]})

    def gap(pid):
        p, s = port[pid]['tilt_deg'], stored[pid]['tilt_deg']
        return abs(p - s) if p is not None and s is not None else -1.0

    cards = [{'pano_id': pid, 'verdict': verdicts.get(pid), 'stored_tilt_deg': stored[pid]['tilt_deg'],
              'rerun_tilt_deg': rerun[pid]['tilt_deg'], 'port_tilt_deg': port[pid]['tilt_deg']}
             for pid in sorted(picked, key=lambda pid: (-gap(pid), pid))]
    return {
        'threshold_deg': threshold,
        'cards_scored': len(port),
        'section_8': dict(SECTION_8),
        'rerun': runs['rerun_vs_stored']['port'],
        'rerun_matches_section_8': runs['rerun_vs_stored']['port_matches_section_8'],
        'gaps': gaps,
        'cards': cards,
    }


def repeat_report_numbers(summary):
    """The fragments of the parity report's "The study's own code, run again" part that come from ``summary``
    (a :func:`repeat` result)."""
    r = summary['rerun']
    out = {
        'rerun tilted': "re-run flags %d of %d" % (r['tilted_flagged'], r['tilted_n']),
        'rerun fine': 'and leaves %d of %d' % (r['fine_left'], r['fine_n']),
    }
    for key, label in REPEAT_GAPS:
        g = summary['gaps'][key]
        out['gap ' + key] = '| %s | %s | %s | %s | %d |' % (
            label, fmt(g['tilt_abs']['median'], '.3f'), fmt(g['tilt_abs']['p90'], '.3f'),
            fmt(g['tilt_abs']['max'], '.3f'), g['over_study_repeat'])
    for c in summary['cards']:
        out['card ' + c['pano_id']] = '| %s | %s | %s | %s | %s |' % (
            c['pano_id'], c['verdict'], fmt(c['stored_tilt_deg'], '.3f'), fmt(c['rerun_tilt_deg'], '.3f'),
            fmt(c['port_tilt_deg'], '.3f'))
    return out


def run_repeat(port_path, study_path, rerun_path, verdicts_path, out):
    with open(verdicts_path, encoding='utf-8') as f:
        verdicts = json.load(f)['verdicts']
    summary = repeat(read_port(port_path), read_study(study_path), read_study_as_port(rerun_path), verdicts)
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=1, sort_keys=True, allow_nan=False)
        f.write('\n')
    r = summary['rerun']
    print('study re-run: tilted %d of %d flagged, fine %d of %d left; matches section 8: %s'
          % (r['tilted_flagged'], r['tilted_n'], r['fine_left'], r['fine_n'], summary['rerun_matches_section_8']))
    for key, label in REPEAT_GAPS:
        t = summary['gaps'][key]['tilt_abs']
        print('%-24s median %s, p90 %s, max %s; over 0.23: %d'
              % (label, fmt(t['median'], '.3f'), fmt(t['p90'], '.3f'), fmt(t['max'], '.3f'),
                 summary['gaps'][key]['over_study_repeat']))


def run_score(port_path, study_path, verdicts_path, out):
    with open(verdicts_path, encoding='utf-8') as f:
        verdicts = json.load(f)['verdicts']
    summary = score(read_port(port_path), read_study(study_path), verdicts)
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=1, sort_keys=True, allow_nan=False)
        f.write('\n')
    p, d = summary['port'], summary['diff']
    print('port: tilted %d of %d flagged, fine %d of %d left; matches section 8: %s'
          % (p['tilted_flagged'], p['tilted_n'], p['fine_left'], p['fine_n'], summary['port_matches_section_8']))
    print('|port - study| tilt: median %s, p90 %s, max %s; flips %d; no estimate %d'
          % (fmt(d['tilt_abs']['median'], '.3f'), fmt(d['tilt_abs']['p90'], '.3f'), fmt(d['tilt_abs']['max'], '.3f'),
             len(summary['flips']), len(summary['no_estimate'])))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    e = sub.add_parser('estimate')
    e.add_argument('--pano-dir', required=True)
    e.add_argument('--sha256', required=True)
    e.add_argument('--out', required=True)
    e.add_argument('--run-record', required=True)
    e.add_argument('--device', default=None)
    s = sub.add_parser('score')
    s.add_argument('--port', required=True)
    s.add_argument('--study', required=True)
    s.add_argument('--verdicts', required=True)
    s.add_argument('--out', required=True)
    r = sub.add_parser('repeat')
    r.add_argument('--port', required=True)
    r.add_argument('--study', required=True, help="the study's stored estimates")
    r.add_argument('--rerun', required=True, help="a fresh run of the study's own estimate command")
    r.add_argument('--verdicts', required=True)
    r.add_argument('--out', required=True)
    a = ap.parse_args(argv)
    if a.cmd == 'estimate':
        run_estimates(a.pano_dir, a.sha256, a.out, a.run_record, a.device)
    elif a.cmd == 'repeat':
        run_repeat(a.port, a.study, a.rerun, a.verdicts, a.out)
    else:
        run_score(a.port, a.study, a.verdicts, a.out)


if __name__ == '__main__':
    main()
