"""Capture golden_depths.json: the real vitb checkpoint on the sample pano (#222 step 3, test 17).

Random weights prove the wrapper is upstream's code; only the pinned checkpoint shows it produces the depths the
deployed models were trained on. This runs that checkpoint on CPU over candidate label views of
samples/sample_pano.jpg and records, per view, the centre depth, the crop half-width, and whether the wrapper equals
upstream's own ``infer_image`` bit for bit (and RGB in equals BGR in).

The pano is prepared as both consumers prepare a stored one: ``cv2.imread`` (BGR), then ``cv2.resize`` to 8192 x 4096
with ``INTER_LINEAR``. Each view is ``geometry.label_view(x_norm, y_norm, fov_h_deg=90.0, size=2048)`` with no tilt
(the sample has no pose record), rendered by ``geometry.render_view``.

A view is golden only when its half-width cannot flip within the tolerance: ``int(6100 / d)`` is the same at
``d - tolerance``, ``d`` and ``d + tolerance``. The rule's bins are ``d**2 / 6100`` wide (1.6 cm at 10 m), so near views
mostly fail that; they are kept in ``near_boundary``, measured but not asserted.

Usage, from the repo root (needs torch, torchvision, OpenCV; huggingface_hub too without --checkpoint)::

    python tests/fixtures/mono_depth/capture.py --checkpoint <vitb .pth> --tolerance 0.005 --out <json>

``--device cuda`` (or ``mps``) runs the same capture on a GPU, compared with upstream's ``infer_image`` on that device;
the provenance then also records the GPU, the CUDA and cuDNN versions, the driver, and the TF32 switches, which
change results on Ampere and later GPUs and are left at PyTorch's defaults, as a consumer would run them.

tests/test_mono_depth_torch.py imports :func:`measure` from this file, so the test and the capture run one code path.
"""

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import platform
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

PANO = os.path.join(REPO_ROOT, 'samples', 'sample_pano.jpg')
PANO_SIZE = (8192, 4096)       # (width, height), as both consumers resize a stored pano

# Candidate label points (x_norm, y_norm) on samples/sample_pano.jpg: curbs, crosswalk paint, sidewalk, manholes,
# a mailbox, road surface, near and far. Chosen by eye from a downscaled copy before any depth was seen.
CANDIDATES = [
    ('crosswalk-left', 0.060, 0.620),
    ('sidewalk-church', 0.120, 0.540),
    ('curb-cone', 0.215, 0.580),
    ('manhole-left', 0.278, 0.704),
    ('corner-curb', 0.330, 0.585),
    ('road-centre-line', 0.440, 0.620),
    ('road-far', 0.495, 0.520),
    ('road-near', 0.550, 0.800),
    ('house-steps', 0.600, 0.560),
    ('side-street-far', 0.745, 0.515),
    ('sidewalk-right', 0.790, 0.560),
    ('curb-right', 0.860, 0.630),
    ('mailbox', 0.894, 0.578),
    ('manhole-right', 0.920, 0.830),
    ('stop-line-right', 0.960, 0.660),
    ('sidewalk-far-left', 0.020, 0.515),
]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def load_views(names=None):
    """``[(name, x_norm, y_norm, view_bgr)]`` for ``names`` (all candidates when None), in that order."""
    import cv2

    from sidewalk_panorama_tools.geometry import label_view, render_view
    from sidewalk_panorama_tools.mono_depth import VIEW_FOV_DEG, VIEW_SIZE_PX

    by_name = {c[0]: c for c in CANDIDATES}
    chosen = [by_name[n] for n in names] if names is not None else CANDIDATES
    pano = cv2.resize(cv2.imread(PANO), PANO_SIZE, interpolation=cv2.INTER_LINEAR)
    out = []
    for name, x, y in chosen:
        view, tilt = label_view(x, y, fov_h_deg=VIEW_FOV_DEG, size=VIEW_SIZE_PX)
        out.append((name, x, y, render_view(pano, view, tilt)))
    return out


def stable(depth_m, tolerance_m, constant=6100):
    """Whether int(constant / d) is the same anywhere in [d - tolerance, d + tolerance]."""
    return int(constant / (depth_m - tolerance_m)) == int(constant / depth_m) == int(constant / (depth_m + tolerance_m))


@contextlib.contextmanager
def upstream_picks(device):
    """Make upstream's own device rule (cuda, else mps, else cpu, read at call time in ``image2tensor``) pick
    ``device`` for the length of the block, so ``infer_image`` runs where the estimator's model is.

    Without it the comparison is wrong on any machine with a GPU: a CPU model would be handed a cuda input. Raises
    ``SystemExit`` for a device that rule can never pick (e.g. ``meta``, or a cuda device other than the current one,
    including any indexed cuda device on a torch without CUDA).
    """
    import torch

    device = torch.device(device)
    if device.type not in ('cpu', 'cuda', 'mps') or (
            device.type == 'cuda' and device.index is not None
            and (not torch.cuda.is_available() or device.index != torch.cuda.current_device())):
        raise SystemExit('upstream infer_image cannot run on %s: it picks cuda (the current device), else mps, else '
                         'cpu' % device)
    real = torch.cuda.is_available, torch.backends.mps.is_available
    torch.cuda.is_available = lambda: device.type == 'cuda'
    torch.backends.mps.is_available = lambda: device.type == 'mps'
    try:
        yield
    finally:
        torch.cuda.is_available, torch.backends.mps.is_available = real


def measure(estimator, names=None, compare_upstream=False):
    """One row per view: the centre depth, the half-width, and (with ``compare_upstream``) the two bit-parity checks."""
    import numpy as np

    from sidewalk_panorama_tools.mono_depth import centre_depth_m, crop_half_px

    if compare_upstream:
        with upstream_picks(estimator.device):      # refuse a device upstream cannot use before the slow part
            pass
    rows = []
    for name, x, y, bgr in load_views(names):
        depth = estimator.infer(bgr, color_order='BGR')
        d = centre_depth_m(depth)
        row = {'name': name, 'x_norm': x, 'y_norm': y, 'centre_depth_m': d, 'crop_half_px': crop_half_px(d),
               'quotient': 6100 / d}
        if compare_upstream:
            with upstream_picks(estimator.device):
                theirs = estimator.model.infer_image(bgr, estimator.provenance['input_size'])
            row['bitwise_equal_to_infer_image'] = bool(np.array_equal(depth, theirs))
            row['rgb_equals_bgr'] = bool(np.array_equal(
                depth, estimator.infer(np.ascontiguousarray(bgr[..., ::-1]), color_order='RGB')))
        rows.append(row)
    return rows


def gpu_provenance(torch, device):
    """What decides a GPU result besides the code: the card, CUDA, cuDNN, the driver and the TF32 switches."""
    if device.type != 'cuda':
        return {}
    try:    # one driver per host, so no device index (nvidia-smi's are physical, torch's logical)
        driver = subprocess.run(['nvidia-smi', '--query-gpu=driver_version', '--format=csv,noheader'],
                                capture_output=True, text=True, check=True).stdout.split()[0]
    except (OSError, subprocess.CalledProcessError, IndexError):
        driver = None
    return {'gpu': torch.cuda.get_device_name(device), 'gpu_capability': list(torch.cuda.get_device_capability(device)),
            'cuda': torch.version.cuda, 'cudnn': torch.backends.cudnn.version(), 'driver': driver,
            'cudnn_allow_tf32': read(lambda: torch.backends.cudnn.allow_tf32),
            'matmul_allow_tf32': read(lambda: torch.backends.cuda.matmul.allow_tf32),
            'float32_matmul_precision': read(torch.get_float32_matmul_precision),
            'cudnn_benchmark': torch.backends.cudnn.benchmark,
            'cudnn_deterministic': torch.backends.cudnn.deterministic}


def read(getter):
    """A setting's value, or None where this torch has renamed or dropped it."""
    try:
        return getter()
    except (AttributeError, RuntimeError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--checkpoint', help='the pinned vitb file; omitted, fetch_checkpoint() supplies it')
    parser.add_argument('--tolerance', type=float, required=True, help='metres; see the module docstring')
    parser.add_argument('--out', default=os.path.join(HERE, 'golden_depths.json'))
    parser.add_argument('--device', default='cpu', help='cpu (the golden file), cuda or mps')
    args = parser.parse_args(argv)

    import numpy as np
    import torch

    from sidewalk_panorama_tools.mono_depth import DepthEstimator, fetch_checkpoint

    with upstream_picks(args.device):       # refuse a device upstream cannot use before fetching or loading anything
        pass
    checkpoint = args.checkpoint or fetch_checkpoint()
    estimator = DepthEstimator(checkpoint=checkpoint, device=args.device)
    rows = measure(estimator, compare_upstream=True)
    for row in rows:
        row['stable'] = stable(row['centre_depth_m'], args.tolerance)
    result = {
        'what': 'Centre depths of the real vitb checkpoint on label views of samples/sample_pano.jpg (#222 step 3). '
                'Written by tests/fixtures/mono_depth/capture.py. Test 17 in tests/test_mono_depth_torch.py '
                '(SIDEWALK_LIVE_DEPTH_TESTS=1) asserts the "views" of golden_depths.json, the CPU capture; any other '
                'capture is a measurement against it (tests/fixtures/mono_depth/manifest.json). "near_boundary" '
                'views are those whose half-width can flip within the tolerance.',
        'captured': datetime.date.today().isoformat(),
        'tolerance_m': args.tolerance,
        'pano': {'file': 'samples/sample_pano.jpg', 'sha256': sha256_file(PANO),
                 'prepared': 'cv2.imread (BGR), cv2.resize to 8192 x 4096 with INTER_LINEAR'},
        'render': 'geometry.label_view(x_norm, y_norm, fov_h_deg=90.0, size=2048), no tilt; geometry.render_view',
        'provenance': dict(estimator.provenance, numpy=np.__version__, python=platform.python_version(),
                           machine=platform.machine(), system=platform.system(),
                           torch_threads=torch.get_num_threads(), **gpu_provenance(torch, estimator.device)),
        'views': [r for r in rows if r['stable']],
        'near_boundary': [r for r in rows if not r['stable']],
    }
    with open(args.out, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(result, f, indent=1)
        f.write('\n')
    for r in rows:
        print('%-18s %8.4f m  half %5d  q %10.4f  stable %-5s  infer_image %s  rgb==bgr %s' % (
            r['name'], r['centre_depth_m'], r['crop_half_px'], r['quotient'], r['stable'],
            r['bitwise_equal_to_infer_image'], r['rgb_equals_bgr']))


if __name__ == '__main__':
    main()
