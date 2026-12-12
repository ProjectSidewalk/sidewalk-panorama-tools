"""Capture the image-tilt study's own results on fixed inputs, for sidewalk_panorama_tools.image_tilt (#270 PR A).

Runs the study's code, imported from a sidewalk-auto-labeler checkout that must be at STUDY_COMMIT with
``scripts/image_tilt_study.py`` unmodified, with the real GeoCalib (the pinned commit and weights), on:

* the base: ``samples/sample_pano.jpg`` through Pillow's ``resize((2048, 1024), Image.BOX)``;
* four rotations of it (tilt / direction 10/90, 45/225, 81/-6, 90/0), each the base re-rendered so that the base's
  up lands at that tilt (b_base = Q @ b_rotated, Q = rotation_taking(level, up).T, the study's own
  ``synthetic_variants`` construction), by :func:`rotated_equirect`: bilinear, pure numpy, this package's
  ``geometry.sample_bilinear``.

The study reads each array as a ``PanoSource`` with M = I; the port reads the same array. Writes, to --out:

* ``golden_tilts.json``: per case, the study's final up, sigma, views used, pass-1 result, every frame's score, the
  chosen frame, every raw GeoCalib call in call order (``gravity.vec3d``, ``roll_uncertainty``,
  ``pitch_uncertainty``; test 5 replays them), how often each failure path fired, and ``near_tie``; the spreads
  of the study's own result (a second GPU run, CPU against GPU, inputs perturbed by one grey level) and the
  tolerance, twice the largest; provenance.
* ``capture-extras.json`` (recorded, not asserted): the port against the study on every case, the native-width pano
  (13312) through both, rotations of 120, 150 and 180 degrees, and seconds per pano on GPU and CPU.
* with --write-pngs, the base as lossless PNG (``equirect-base.png``, the one committed: it pins the JPEG decode). The
  rotations are not written: :func:`case_arrays` rebuilds them from the base, and each case's sha256 in the golden
  file checks the rebuild (#270: the five PNGs came to 11.8 MB; the rebuild matched byte for byte under a second numpy
  and Pillow on the capture machine).

Run from the repo root in a venv with torch, GeoCalib at the pinned commit (with kornia and OpenCV) and Pillow:

    python tests/fixtures/image_tilt/capture.py --study <sidewalk-auto-labeler checkout> --out tests/fixtures/image_tilt

The opt-in test in tests/test_image_tilt.py imports :func:`case_arrays` and :func:`measure_port` from here, so the
capture and the test read the inputs and run the port one way.
"""

import argparse
import hashlib
import importlib.util
import json
import math
import os
import platform
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from sidewalk_panorama_tools import geometry  # noqa: E402
from sidewalk_panorama_tools import image_tilt as it  # noqa: E402

STUDY_COMMIT = it.STUDY_COMMIT
STUDY_FILE = 'scripts/image_tilt_study.py'
SAMPLE = os.path.join(REPO_ROOT, 'samples', 'sample_pano.jpg')
BASE_SIZE = (2048, 1024)

#: (name, tilt_deg, direction_deg). The first five are the golden cases; the rest are recorded only.
CASES = (('base', 0.0, 0.0), ('t10-d90', 10.0, 90.0), ('t45-d225', 45.0, 225.0), ('t81-d-6', 81.0, -6.0),
         ('t90-d0', 90.0, 0.0))
OVER_90 = (('t120-d0', 120.0, 0.0), ('t150-d0', 150.0, 0.0), ('t180-d0', 180.0, 0.0))
NEAR_TIE = 0.05            # best two frame scores within 5% of the best: asserted on neither
PERTURB_SEED = 270
RDF_TO_RFU = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]])


# ---------------------------------------------------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------------------------------------------------

def base_equirect():
    """samples/sample_pano.jpg (13312 x 6656) as a 2048 x 1024 RGB uint8 array, Pillow BOX resize."""
    from PIL import Image
    with Image.open(SAMPLE) as im:
        return np.asarray(im.convert('RGB').resize(BASE_SIZE, Image.BOX))


def native_equirect():
    from PIL import Image
    with Image.open(SAMPLE) as im:
        return np.asarray(im.convert('RGB'))


def rotated_equirect(eq, tilt_deg, direction_deg):
    """``eq`` re-rendered so its up lands at (tilt, direction): output ray r -> source ray Q @ r, with
    Q = rotation_taking(level, up_from_tilt(tilt, direction)).T; bilinear, seam-wrapping (geometry.sample_bilinear)."""
    if tilt_deg == 0.0:
        return eq
    h, w = eq.shape[:2]
    Q = it.candidate_frame(tilt_deg, direction_deg).T
    lon = (np.arange(w) + 0.5) / w * 360.0 - 180.0
    lat = 90.0 - (np.arange(h) + 0.5) / h * 180.0
    LON, LAT = np.meshgrid(lon, lat)
    blon, blat = geometry.rays_to_lonlat(geometry.lonlat_to_ray(LON, LAT), Q)
    sx, sy = geometry.lonlat_to_pano_px(blon, blat, w, h)
    return geometry.sample_bilinear(eq, sx, sy)


def array_sha256(a):
    return hashlib.sha256(np.ascontiguousarray(a).tobytes()).hexdigest()


def png_name(name):
    return 'equirect-%s.png' % name


def case_arrays(names=None, fixtures=HERE):
    """{name: array} for the golden cases: each from its PNG in ``fixtures`` when present, else rebuilt (the base
    from samples/sample_pano.jpg, the rotations from the base)."""
    from PIL import Image
    out = {}
    base = None
    for name, t, d in CASES:
        if names is not None and name not in names:
            continue
        p = os.path.join(fixtures, png_name(name))
        if os.path.exists(p):
            with Image.open(p) as im:
                out[name] = np.asarray(im.convert('RGB'))
            continue
        if base is None:
            bp = os.path.join(fixtures, png_name('base'))
            if os.path.exists(bp):
                with Image.open(bp) as im:
                    base = np.asarray(im.convert('RGB'))
            else:
                base = base_equirect()
        out[name] = rotated_equirect(base, t, d)
    return out


# ---------------------------------------------------------------------------------------------------------------------
# The study, recorded
# ---------------------------------------------------------------------------------------------------------------------

def load_study(checkout):
    """The study module from ``checkout``, refused unless HEAD is STUDY_COMMIT and the file is unmodified."""
    head = subprocess.run(['git', '-C', checkout, 'rev-parse', 'HEAD'], capture_output=True, text=True,
                          check=True).stdout.strip()
    if head != STUDY_COMMIT:
        raise SystemExit('the study checkout is at %s, not %s' % (head, STUDY_COMMIT))
    dirty = subprocess.run(['git', '-C', checkout, 'status', '--porcelain', '--', STUDY_FILE], capture_output=True,
                           text=True, check=True).stdout.strip()
    if dirty:
        raise SystemExit('%s is modified in the study checkout' % STUDY_FILE)
    spec = importlib.util.spec_from_file_location('image_tilt_study', os.path.join(checkout, STUDY_FILE))
    st = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(st)
    return st


class RecordingStudy:
    """The study's GeoCalibEstimator on one device, recording every model call and every frame it scores."""

    def __init__(self, st, device):
        self.st = st
        self.est = st.GeoCalibEstimator()          # GeoCalib(): upstream's loader, from the hub cache checked below
        self.est.device = device
        self.est.model = self.est.model.to(device)
        self.calls, self.frames = [], []
        real_calibrate = self.est.model.calibrate
        real_four = self.est.four_views

        def calibrate(img, **kwargs):
            res = real_calibrate(img, **kwargs)
            self.calls.append({
                'vec3d': res['gravity'].vec3d.detach().cpu().numpy().astype(float).tolist(),
                'roll_uncertainty': res['roll_uncertainty'].detach().cpu().numpy().astype(float).reshape(-1).tolist(),
                'pitch_uncertainty': res['pitch_uncertainty'].detach().cpu().numpy().astype(float).reshape(-1)
                .tolist()})
            return res

        def four_views(src):
            up, s, n, q = real_four(src)
            self.frames.append({'up': [float(x) for x in up], 'sigma_deg': s, 'support': n, 'score': q})
            return up, s, n, q

        self.est.model.calibrate = calibrate
        self.est.four_views = four_views

    def run(self, eq):
        st = self.st
        self.calls, self.frames = [], []
        t0 = time.perf_counter()
        r = st.run_estimator(self.est, st.PanoSource(eq), passes=2)
        seconds = time.perf_counter() - t0
        scores = [f['score'] for f in self.frames[:9]]
        best = min(range(9), key=lambda i: (scores[i], i))
        C = st.rotation_taking(st.LEVEL_UP, st.up_from_tilt(*st.GEOCALIB_CANDIDATES[best]))
        pass1 = st.unit(C @ np.asarray(self.frames[best]['up']))
        ordered = sorted(scores)
        return {
            'up_rfu': [float(x) for x in RDF_TO_RFU @ r['up']], 'up_study_frame': [float(x) for x in r['up']],
            'sigma_deg': r['sigma_deg'], 'views_used': r['support'],
            'pass1_up_rfu': [float(x) for x in RDF_TO_RFU @ pass1], 'pass1_sigma_deg': self.frames[best]['sigma_deg'],
            'pass1_views_used': self.frames[best]['support'],
            'frame_index': best, 'search_frame': list(it.CANDIDATE_FRAMES[best]), 'frame_scores': scores,
            'near_tie': bool((ordered[1] - ordered[0]) / ordered[0] < NEAR_TIE),
            'score_gap': (ordered[1] - ordered[0]) / ordered[0],
            'failures': failure_counts(self.calls), 'calls': list(self.calls), 'seconds': seconds}


def failure_counts(calls):
    """How often each of image_tilt's failure paths would fire on these raw outputs."""
    out = {'zero_sigma': 0, 'nonfinite_sigma': 0, 'nonfinite_up': 0}
    for c in calls:
        for k in range(4):
            _, why = it.view_sigma_deg(c['roll_uncertainty'][k], c['pitch_uncertainty'][k])
            if why:
                out[why] += 1
            if not np.isfinite(c['vec3d'][k]).all():
                out['nonfinite_up'] += 1
    return out


def angle_deg(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    c = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def perturbed(eq, seed=PERTURB_SEED):
    """``eq`` with every channel of every pixel moved by -1, 0 or +1 grey level (seeded), clipped."""
    noise = np.random.default_rng(seed).integers(-1, 2, eq.shape)
    return np.clip(eq.astype(np.int16) + noise, 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------------------------------------------------
# The port
# ---------------------------------------------------------------------------------------------------------------------

def estimate_dict(e):
    return {'up_rfu': list(e.up_rfu), 'tilt_deg': e.tilt_deg, 'direction_deg': e.direction_deg,
            'sigma_deg': e.sigma_deg, 'views_used': e.views_used, 'search_frame': list(e.search_frame),
            'frame_scores': list(e.frame_scores), 'pass1_up_rfu': list(e.pass1_up_rfu),
            'reduction_factor': e.reduction_factor, 'failures': dict(e.failures)}


def measure_port(estimator, arrays, golden_cases):
    """The port on each case against the golden study result: {name: dict(estimate, angle_deg, pass1_angle_deg,
    same_frame, seconds)}. Shared by the capture and the opt-in test."""
    out = {}
    for name, eq in arrays.items():
        g = golden_cases[name]
        t0 = time.perf_counter()
        e = estimator.estimate(eq)
        seconds = time.perf_counter() - t0
        out[name] = {'estimate': estimate_dict(e), 'angle_deg': angle_deg(e.up_rfu, g['study']['up_rfu']),
                     'pass1_angle_deg': angle_deg(e.pass1_up_rfu, g['study']['pass1_up_rfu']),
                     'same_frame': list(e.search_frame) == g['study']['search_frame'], 'seconds': seconds}
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Provenance and the run
# ---------------------------------------------------------------------------------------------------------------------

def provenance(torch, device):
    import PIL
    rec = it._geocalib_install_record() or {}
    weights = os.path.join(torch.hub.get_dir(), 'geocalib', 'pinhole.tar')
    prov = {'study_commit': STUDY_COMMIT,
            'geocalib_commit': (rec.get('vcs_info') or {}).get('commit_id', 'unknown'),
            'weights_file': 'torch hub cache geocalib/pinhole.tar (upstream loader, GeoCalib())',
            'weights_size': os.path.getsize(weights), 'weights_sha256': it._sha256(weights),
            'torch': torch.__version__, 'cuda': torch.version.cuda,
            'cudnn': torch.backends.cudnn.version() if torch.backends.cudnn.is_available() else None,
            'gpu': torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
            'tf32_matmul': torch.backends.cuda.matmul.allow_tf32, 'tf32_cudnn': torch.backends.cudnn.allow_tf32,
            'numpy': np.__version__, 'pillow': PIL.__version__, 'python': platform.python_version(),
            'system': platform.system(), 'machine': platform.machine(), 'torch_threads': torch.get_num_threads(),
            'captured': time.strftime('%Y-%m-%d'), 'device': device}
    try:
        import cv2
        prov['cv2'] = cv2.__version__
    except ImportError:
        prov['cv2'] = None
    if prov['weights_size'] != it.WEIGHTS_SIZE or prov['weights_sha256'] != it.WEIGHTS_SHA256:
        raise SystemExit('the cached GeoCalib weights are not the pinned file: %r' % (prov,))
    if prov['geocalib_commit'] != it.GEOCALIB_COMMIT:
        raise SystemExit('GeoCalib is at %s, not %s' % (prov['geocalib_commit'], it.GEOCALIB_COMMIT))
    return prov


def write_manifest(out):
    """manifest.json: every file this capture wrote into ``out``, with its size and sha256, and how it was made."""
    files = {}
    for name in sorted(os.listdir(out)):
        if name == 'manifest.json' or not (name.endswith('.png') or name.endswith('.json')):
            continue
        path = os.path.join(out, name)
        files[name] = {'bytes': os.path.getsize(path), 'sha256': it._sha256(path)}
    pngs = {n: f for n, f in files.items() if n.endswith('.png')}
    manifest = {
        'what': 'Fixtures for sidewalk_panorama_tools.image_tilt (#270): the study\'s golden tilts, the recorded extras, '
                'and the input equirects, all written by capture.py.',
        'made_by': 'python tests/fixtures/image_tilt/capture.py --study <sidewalk-auto-labeler checkout at %s> '
                   '--out tests/fixtures/image_tilt [--write-pngs]' % STUDY_COMMIT,
        'inputs': {'samples/sample_pano.jpg': {'bytes': os.path.getsize(SAMPLE), 'sha256': it._sha256(SAMPLE)}},
        'equirects': 'equirect-base.png: lossless PNG of the base array the study and the port read. The four '
                     'rotations are rebuilt from it by case_arrays() (capture.rotated_equirect); golden_tilts.json, '
                     'cases.<case>.array_sha256, is the sha256 of each case\'s RGB bytes and checks the rebuild. At '
                     'capture the five PNGs were 2,234,154 (base), 2,107,338 (t10-d90), 2,316,487 (t45-d225), '
                     '2,563,405 (t81-d-6) and 2,556,274 (t90-d0) bytes, 11,777,658 in all; only the base is committed.',
        'png_bytes_total': sum(f['bytes'] for f in pngs.values()),
        'files': files}
    with open(os.path.join(out, 'manifest.json'), 'w', encoding='utf-8', newline='\n') as f:
        json.dump(manifest, f, indent=1)
        f.write('\n')
    return manifest


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--study', required=True, help='sidewalk-auto-labeler checkout at %s' % STUDY_COMMIT)
    ap.add_argument('--out', required=True)
    ap.add_argument('--write-pngs', action='store_true')
    ap.add_argument('--skip-extras', action='store_true')
    ap.add_argument('--manifest-only', action='store_true', help='only (re)write manifest.json for the files in --out')
    args = ap.parse_args(argv)
    if args.manifest_only:
        write_manifest(args.out)
        return
    import torch
    st = load_study(args.study)
    if not torch.cuda.is_available():
        raise SystemExit('the capture runs the study on a CUDA GPU and on the CPU; no GPU here')
    prov = provenance(torch, 'cuda')
    os.makedirs(args.out, exist_ok=True)

    base = base_equirect()
    arrays = {name: rotated_equirect(base, t, d) for name, t, d in CASES}
    if args.write_pngs:
        from PIL import Image
        Image.fromarray(arrays['base']).save(os.path.join(args.out, png_name('base')), format='PNG', optimize=True)

    gpu, cpu = RecordingStudy(st, 'cuda'), RecordingStudy(st, 'cpu')
    cases, spreads = {}, {}
    for name, t, d in CASES:
        eq = arrays[name]
        first = gpu.run(eq)
        again = gpu.run(eq)
        on_cpu = cpu.run(eq)
        noisy = gpu.run(perturbed(eq))
        cases[name] = {'tilt_deg': t, 'direction_deg': d, 'nominal_up_rfu': list(it.up_from_tilt(t, d)),
                       'png': png_name(name), 'array_sha256': array_sha256(eq), 'shape': list(eq.shape),
                       'study': first}
        spreads[name] = {}
        for label, other in (('repeat_gpu', again), ('cpu_vs_gpu', on_cpu), ('perturbed_1_grey', noisy)):
            spreads[name][label] = {'angle_deg': angle_deg(first['up_rfu'], other['up_rfu']),
                                    'pass1_angle_deg': angle_deg(first['pass1_up_rfu'], other['pass1_up_rfu']),
                                    'same_frame': first['frame_index'] == other['frame_index'],
                                    'frame_index': other['frame_index'], 'up_rfu': other['up_rfu'],
                                    'near_tie': other['near_tie']}
        print('%s: study tilt %.3f, frame %d, gap %.3f; spreads %s' % (
            name, it.tilt_and_direction(first['up_rfu'])[0], first['frame_index'], first['score_gap'],
            {k: round(v['angle_deg'], 5) for k, v in spreads[name].items()}), flush=True)
    asserted = [n for n in cases if not cases[n]['study']['near_tie']]
    largest = max(v['angle_deg'] for n in asserted for v in spreads[n].values())
    golden = {
        'what': 'The image-tilt study\'s own results (sidewalk-auto-labeler scripts/image_tilt_study.py at %s, '
                'GeoCalib path, two passes) on samples/sample_pano.jpg at 2048 x 1024 and four rotations of it. '
                'Written by tests/fixtures/image_tilt/capture.py. Test 5 in tests/test_image_tilt.py replays each '
                'case\'s raw GeoCalib calls through the port; the opt-in live test runs the port with the real '
                'model and asserts the cases not marked near_tie within tolerance_deg.' % STUDY_COMMIT,
        'base': 'samples/sample_pano.jpg (sha256 %s) via PIL resize((2048, 1024), Image.BOX); rotations by '
                'capture.rotated_equirect' % it._sha256(SAMPLE),
        'tolerance_deg': 2.0 * largest, 'largest_spread_deg': largest,
        'tolerance_rule': 'twice the largest angle between the study\'s first GPU run and (a second GPU run, a '
                          'CPU run, a run on the input perturbed by one grey level), over the cases not near_tie',
        'near_tie_rule': 'best two frame scores within %g of the best' % NEAR_TIE,
        'replay_tolerance': 1e-9, 'provenance': prov, 'cases': cases, 'spreads': spreads}
    with open(os.path.join(args.out, 'golden_tilts.json'), 'w', encoding='utf-8', newline='\n') as f:
        json.dump(golden, f, indent=1)
    print('tolerance %.5f deg (largest spread %.5f)' % (golden['tolerance_deg'], largest), flush=True)
    if args.skip_extras:
        return

    extras = {'what': 'Recorded, not asserted: the port against the golden study results, the native-width pano, '
                      'rotations past 90 degrees, seconds per pano. Written by capture.py beside golden_tilts.json.',
              'provenance': prov}
    port_gpu = it.TiltEstimator(device='cuda')
    port_cpu = it.TiltEstimator(device='cpu')
    extras['port_gpu'] = measure_port(port_gpu, arrays, cases)
    extras['port_cpu'] = measure_port(port_cpu, arrays, cases)
    for name, r in extras['port_gpu'].items():
        print('port gpu %s: %.5f deg from the study, same frame %s, %.2f s' % (
            name, r['angle_deg'], r['same_frame'], r['seconds']), flush=True)
    extras['study_seconds'] = {'gpu': {n: cases[n]['study']['seconds'] for n in cases}}
    over = {}
    for name, t, d in OVER_90:
        eq = rotated_equirect(base, t, d)
        s = gpu.run(eq)
        p = port_gpu.estimate(eq)
        over[name] = {'tilt_deg': t, 'direction_deg': d, 'nominal_up_rfu': list(it.up_from_tilt(t, d)),
                      'study': {k: s[k] for k in ('up_rfu', 'sigma_deg', 'views_used', 'search_frame',
                                                   'frame_scores', 'near_tie', 'failures')},
                      'study_angle_to_nominal_deg': angle_deg(s['up_rfu'], it.up_from_tilt(t, d)),
                      'port': estimate_dict(p), 'port_angle_to_study_deg': angle_deg(p.up_rfu, s['up_rfu']),
                      'port_angle_to_nominal_deg': angle_deg(p.up_rfu, it.up_from_tilt(t, d))}
        print('%s: study %.2f deg from nominal, port %.2f' % (
            name, over[name]['study_angle_to_nominal_deg'], over[name]['port_angle_to_nominal_deg']), flush=True)
    extras['over_90'] = over
    native = native_equirect()
    s = gpu.run(native)
    t0 = time.perf_counter()
    p = port_gpu.estimate(native)
    port_seconds = time.perf_counter() - t0
    extras['native_13312'] = {
        'study': {k: s[k] for k in ('up_rfu', 'sigma_deg', 'views_used', 'search_frame', 'near_tie', 'seconds',
                                     'failures')},
        'port': estimate_dict(p), 'port_seconds': port_seconds,
        'port_angle_to_study_native_deg': angle_deg(p.up_rfu, s['up_rfu']),
        'study_native_to_study_2048_deg': angle_deg(s['up_rfu'], cases['base']['study']['up_rfu']),
        'port_native_to_study_2048_deg': angle_deg(p.up_rfu, cases['base']['study']['up_rfu'])}
    print('native: %r' % ({k: v for k, v in extras['native_13312'].items() if k.endswith('_deg')},), flush=True)
    with open(os.path.join(args.out, 'capture-extras.json'), 'w', encoding='utf-8', newline='\n') as f:
        json.dump(extras, f, indent=1)
    write_manifest(args.out)


if __name__ == '__main__':
    main()
