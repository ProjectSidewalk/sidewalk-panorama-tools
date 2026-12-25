"""Monocular metric depth with Depth Anything V2, and the ``6100 / depth`` crop rule, defined once (#222 step 3).

Two things that training (sidewalk-validator-ai) and serving (sidewalk-ai-api) must share, or a model is trained on
one crop and served another with no error anywhere (docs/geometry.md, "Monocular depth and the crop"):

* **The crop rule** (numpy only): the depth at the centre pixel of a 2048 px, 90 degree label view sets the crop's
  half-width, ``int(6100 / depth_m)``; the square is cut around the view centre, clipped to the frame, and resized to
  a 640 px long side with ``cv2.INTER_CUBIC``.
* **The depth model**: :class:`DepthEstimator`, Depth Anything V2 metric, trained on Virtual KITTI with an 80 m
  maximum, ``vitb`` by default. The model code is upstream's, vendored verbatim at :data:`UPSTREAM_COMMIT` in
  ``sidewalk_panorama_tools/_vendor/depth_anything_v2/``; the three checkpoints are pinned by Hugging Face revision,
  sha256 and size, and nothing else loads.

This is not Google's depth map (``docs/depth.md``, the scraper's ``.depth.npz``) and not CropRunner's ``v3-depth``
sizing rule.

What to install: the rule needs only the base install. :func:`centre_crop` and :func:`depth_sized_crop` need OpenCV,
either ``opencv-python`` or ``opencv-python-headless`` (never both), which no extra installs, because both consumers
already pin one. :class:`DepthEstimator` needs the ``[depth]`` extra (torch, torchvision, huggingface_hub) plus
OpenCV. Each is imported inside the function that needs it, so this module imports on the base install.

Usage::

    from sidewalk_panorama_tools.geometry import label_view, render_view
    from sidewalk_panorama_tools.mono_depth import DepthEstimator, VIEW_SIZE_PX, VIEW_FOV_DEG, depth_sized_crop

    estimator = DepthEstimator()                           # vitb; the pinned file from the Hugging Face cache
    view, tilt = label_view(x_norm, y_norm, fov_h_deg=VIEW_FOV_DEG, size=VIEW_SIZE_PX, camera_pitch=pitch)
    view_rgb = render_view(pano_rgb, view, tilt)          # an 8192 x 4096 pano
    depth_m = estimator.depth_at_centre(view_rgb, color_order='RGB')
    crop, crop_half, clipped = depth_sized_crop(view_rgb, depth_m)
"""

import hashlib
import math
import numbers
import operator
import os
import types
from collections import namedtuple

import numpy as np

CROP_DEPTH_CONSTANT = 6100      # px * m: the crop's half-width is int(CROP_DEPTH_CONSTANT / depth_m), on the view below
VIEW_SIZE_PX = 2048             # the label view the constant is defined on: 2048 px wide (8192 // 4) ...
VIEW_FOV_DEG = 90.0             # ... with a 90 degree horizontal field of view
CROP_LONG_SIDE_PX = 640         # the crop is resized to this long side

DEFAULT_ENCODER = 'vitb'        # the one default: every signature in this module reads it
DATASET = 'vkitti'              # the metric checkpoints trained on Virtual KITTI ...
MAX_DEPTH_M = 80                # ... to this maximum depth, which the checkpoint file does not record
INPUT_SIZE = 518                # upstream's default: the short side the model sees, a multiple of 14
UPSTREAM_REPO = 'https://github.com/DepthAnything/Depth-Anything-V2'
UPSTREAM_COMMIT = 'a561b849ebae10a6f5ef49e26c83cbbcd36c71bf'

Checkpoint = namedtuple('Checkpoint', 'repo_id filename revision sha256 size')
Checkpoint.__doc__ = """A pinned checkpoint: the Hugging Face repo and file, the commit it is read at, its sha256 and
its size in bytes."""

# Read from the Hub on 2026-12-08. Each revision is a commit, never a branch, so the Hub serves the same bytes for
# ever; the sha256 is checked anyway, on every load, because the Hub library does not re-hash a file in its cache.
CHECKPOINTS = types.MappingProxyType({
    'vits': Checkpoint('depth-anything/Depth-Anything-V2-Metric-VKITTI-Small',
                       'depth_anything_v2_metric_vkitti_vits.pth', 'c725b8589bdf6ab04072cab74c0467830db80d6d',
                       '9203e538d35255c90dda4b7fedb47ff33fe725497bcca3b1e53b3a65ee63f0cb', 99221808),
    'vitb': Checkpoint('depth-anything/Depth-Anything-V2-Metric-VKITTI-Base',
                       'depth_anything_v2_metric_vkitti_vitb.pth', 'e96fd0c8cedf1825a55b9c61309f754982948df0',
                       '4dad67a7cc10b462bca48e6b8569c762b8eb3c1adada170a3851a6d3ba37bb3e', 389964656),
    'vitl': Checkpoint('depth-anything/Depth-Anything-V2-Metric-VKITTI-Large',
                       'depth_anything_v2_metric_vkitti_vitl.pth', '070e97e4b80e317ec1d03c19927304f4091a180b',
                       '239b1054a369e66da2576e9a118d6d7c12d90dc8ebe609579a9a09cd8e05fe38', 1341401064),
})

# Upstream's metric_depth/run.py model_configs at UPSTREAM_COMMIT, without vitg (no metric vitg checkpoint exists).
MODEL_CONFIGS = types.MappingProxyType({
    'vits': {'encoder': 'vits', 'features': 64, 'out_channels': [48, 96, 192, 384]},
    'vitb': {'encoder': 'vitb', 'features': 128, 'out_channels': [96, 192, 384, 768]},
    'vitl': {'encoder': 'vitl', 'features': 256, 'out_channels': [256, 512, 1024, 1024]},
})

COLOR_ORDERS = ('RGB', 'BGR')

_OPENCV_HINT = ('install OpenCV: opencv-python or opencv-python-headless, either one but never both in one '
                'environment (it is not in the [depth] extra, because each consumer already pins its own build)')


class CheckpointMismatchError(ValueError):
    """A checkpoint file that is not the pinned file for its encoder (size or sha256)."""


# ---------------------------------------------------------------------------------------------------------------------
# The crop rule: numpy only
# ---------------------------------------------------------------------------------------------------------------------

def _positive_finite(value, what) -> float:
    """``value`` as a Python float, refusing anything that is not a finite, positive real scalar."""
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, numbers.Real):
        raise ValueError('%s must be a real number, not %r' % (what, value))
    x = float(value)
    if not math.isfinite(x) or x <= 0:
        raise ValueError('%s must be finite and positive, not %r' % (what, value))
    return x


def _positive_int(value, what) -> int:
    if isinstance(value, (bool, np.bool_)):
        raise ValueError('%s must be an integer, not %r' % (what, value))
    try:
        n = operator.index(value)
    except TypeError:
        raise ValueError('%s must be an integer, not %r' % (what, value)) from None
    if n < 1:
        raise ValueError('%s must be at least 1, not %r' % (what, value))
    return n


def centre_depth_m(depth_map) -> float:
    """The depth at the view's centre pixel, ``depth_map[h // 2, w // 2]``, as a Python float.

    The statistic the constant was set with: one pixel, not a window or a median (sidewalk-validator-ai#21).
    """
    a = np.asarray(depth_map)
    if a.ndim != 2 or 0 in a.shape:
        raise ValueError('depth_map must be a non-empty (H, W) array, not shape %r' % (a.shape,))
    h, w = a.shape
    return float(a[h // 2, w // 2])


def crop_half_px(depth_m, *, constant=CROP_DEPTH_CONSTANT) -> int:
    """The crop's half-width in pixels: ``int(constant / float(depth_m))``, truncated, never rounded.

    ``depth_m`` is converted to a Python float first, so a float32 depth gives the float64 answer: an int divided by
    a float32 stays float32 and can land one pixel higher, as can the reciprocal form ``int((1 / d) * 6100)``.
    Raises ``ValueError`` for a depth or constant that is not a finite, positive real number (``bool`` included),
    and for a quotient that overflows.

    >>> crop_half_px(10.0)
    610
    """
    d = _positive_finite(depth_m, 'depth_m')
    q = _positive_finite(constant, 'constant') / d
    if not math.isfinite(q):
        raise ValueError('constant / depth_m overflows for depth_m %r' % (depth_m,))
    return int(q)


def crop_box(crop_half, width, height):
    """The crop square of half-width ``crop_half`` around the centre of a ``width`` x ``height`` view, clipped to the
    frame: ``(x0, y0, x1, y1, clipped)``, for ``view[y0:y1, x0:x1]``.

    The centre is ``(width // 2, height // 2)``. ``clipped`` is True when the square reached past an edge and was cut
    short: a half-width of 1024 on a 2048 view is the whole view and not clipped, 1025 is clipped. A half-width
    below 1 is refused (it would be an empty crop).

    >>> crop_box(610, 2048, 2048)
    (414, 414, 1634, 1634, False)
    """
    half = _positive_int(crop_half, 'crop_half')
    width, height = _positive_int(width, 'width'), _positive_int(height, 'height')
    cx, cy = width // 2, height // 2
    clipped = cx - half < 0 or cy - half < 0 or cx + half > width or cy + half > height
    return max(0, cx - half), max(0, cy - half), min(width, cx + half), min(height, cy + half), bool(clipped)


def resized_dims(crop_width, crop_height, long_side=CROP_LONG_SIDE_PX):
    """``(width, height)`` to resize a ``crop_width`` x ``crop_height`` crop to: the long side becomes ``long_side``
    and the short side ``int(long_side * short / long)``, truncated (a square takes the second branch).

    >>> resized_dims(2048, 1024)
    (640, 320)
    """
    w, h = _positive_int(crop_width, 'crop_width'), _positive_int(crop_height, 'crop_height')
    long_side = _positive_int(long_side, 'long_side')
    if w > h:
        dims = long_side, int(long_side * h / w)
    else:
        dims = int(long_side * w / h), long_side
    if min(dims) < 1:
        raise ValueError('a %d x %d crop resizes to %r at a %d px long side' % (w, h, dims, long_side))
    return dims


# ---------------------------------------------------------------------------------------------------------------------
# The pixel crop: needs OpenCV
# ---------------------------------------------------------------------------------------------------------------------

def _cv2():
    try:
        import cv2  # deferred: OpenCV is the consumer's own install, never a dependency of the package
    except ImportError as e:
        raise ImportError('sidewalk_panorama_tools.mono_depth needs OpenCV for this call: ' + _OPENCV_HINT) from e
    return cv2


def centre_crop(view_img, crop_half, *, long_side=CROP_LONG_SIDE_PX):
    """Cut :func:`crop_box`'s square out of ``view_img`` and resize it with ``cv2.INTER_CUBIC`` to :func:`resized_dims`:
    ``(crop, crop_half, clipped)``.

    ``view_img`` is an (H, W) or (H, W, C) array. The resize works per channel, so the image's channel order is kept:
    RGB in, RGB out. Needs OpenCV.
    """
    cv2 = _cv2()
    if not isinstance(view_img, np.ndarray) or view_img.ndim not in (2, 3):
        raise ValueError('view_img must be an (H, W) or (H, W, C) array')
    h, w = view_img.shape[:2]
    x0, y0, x1, y1, clipped = crop_box(crop_half, w, h)
    size = resized_dims(x1 - x0, y1 - y0, long_side)
    crop = cv2.resize(view_img[y0:y1, x0:x1], size, interpolation=cv2.INTER_CUBIC)
    return crop, operator.index(crop_half), clipped


def depth_sized_crop(view_img, depth_m, *, constant=CROP_DEPTH_CONSTANT, long_side=CROP_LONG_SIDE_PX):
    """:func:`centre_crop` with the half-width :func:`crop_half_px` gives for ``depth_m``:
    ``(crop, crop_half, clipped)``. Needs OpenCV."""
    return centre_crop(view_img, crop_half_px(depth_m, constant=constant), long_side=long_side)


# ---------------------------------------------------------------------------------------------------------------------
# The model: needs the [depth] extra and OpenCV
# ---------------------------------------------------------------------------------------------------------------------

def _checkpoint(encoder) -> Checkpoint:
    if not isinstance(encoder, str) or encoder not in CHECKPOINTS:
        raise ValueError('encoder must be one of %s, not %r' % (sorted(CHECKPOINTS), encoder))
    return CHECKPOINTS[encoder]


def _torch():
    try:
        import torch  # deferred: the [depth] extra, never a dependency of the package
        import torchvision  # noqa: F401  (upstream's dpt.py imports it)
    except ImportError as e:
        raise ImportError('sidewalk_panorama_tools.mono_depth.DepthEstimator needs torch and torchvision: install the '
                          '[depth] extra, pip install "sidewalk-panorama-tools[depth] @ git+https://github.com/'
                          'ProjectSidewalk/sidewalk-panorama-tools@<tag>"') from e
    return torch


def _vendored():
    """Upstream's model class and transforms, from the vendored tree, and whether its xformers path is active."""
    from ._vendor.depth_anything_v2 import dpt
    from ._vendor.depth_anything_v2.dinov2_layers import attention
    from ._vendor.depth_anything_v2.util import transform
    return types.SimpleNamespace(DepthAnythingV2=dpt.DepthAnythingV2, transform=transform,
                                 xformers=bool(attention.XFORMERS_AVAILABLE))


def _sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def verify_checkpoint(path, encoder=DEFAULT_ENCODER) -> str:
    """Raise :class:`CheckpointMismatchError` unless the file at ``path`` is ``encoder``'s pinned checkpoint (its size,
    then its sha256); return the path as a ``str``. A missing file raises the file system's own error."""
    ck = _checkpoint(encoder)
    path = os.fspath(path)
    size = os.path.getsize(path)
    if size != ck.size:
        raise CheckpointMismatchError('%s is %d bytes; the pinned %s checkpoint is %d bytes' % (
            path, size, encoder, ck.size))
    digest = _sha256(path)
    if digest != ck.sha256:
        raise CheckpointMismatchError('%s has sha256 %s; the pinned %s checkpoint has %s' % (
            path, digest, encoder, ck.sha256))
    return path


def fetch_checkpoint(encoder=DEFAULT_ENCODER, *, cache_dir=None) -> str:
    """The pinned ``encoder`` checkpoint's local path: downloaded at the pinned revision on first use, then from the
    Hugging Face cache, and hashed every time.

    Through ``huggingface_hub.hf_hub_download`` (the ``[depth]`` extra), so the standard cache and its settings apply:
    ``HF_HOME``, ``HF_HUB_CACHE``, and ``HF_HUB_OFFLINE=1`` once the file is cached (a Docker image can call this at
    build time and run offline). ``cache_dir`` overrides the cache directory. Raises
    :class:`CheckpointMismatchError` if the cached file is not the pinned one.
    """
    ck = _checkpoint(encoder)
    try:
        from huggingface_hub import hf_hub_download  # deferred: the [depth] extra
    except ImportError as e:
        raise ImportError('sidewalk_panorama_tools.mono_depth.fetch_checkpoint needs huggingface_hub: install the '
                          '[depth] extra, or pass a pre-staged file as DepthEstimator(checkpoint=...)') from e
    # Four arguments only: consumers run huggingface_hub releases from 0.34 to 2.x.
    path = hf_hub_download(repo_id=ck.repo_id, filename=ck.filename, revision=ck.revision, cache_dir=cache_dir)
    return verify_checkpoint(path, encoder)


def _resolve_device(torch, device):
    """``device`` as a ``torch.device``; None is upstream's own order, cuda, else mps, else cpu."""
    if device is not None:
        return torch.device(device)
    if torch.cuda.is_available():
        return torch.device('cuda')
    if torch.backends.mps.is_available():
        return torch.device('mps')
    return torch.device('cpu')


class DepthEstimator:
    """Depth Anything V2 metric (Virtual KITTI, 80 m maximum) on one device.

    ``encoder`` is ``'vitb'`` (:data:`DEFAULT_ENCODER`), ``'vits'`` or ``'vitl'``. With ``checkpoint=None`` the pinned
    file comes from :func:`fetch_checkpoint` (``cache_dir`` passed on); a ``checkpoint`` path, a pre-staged copy on a
    cluster's storage for example, must be the pinned file for its encoder and makes no Hub call. Nothing else
    loads: a checkpoint trained to another maximum depth has the same shapes, loads cleanly and returns depths
    scaled by the ratio, so supporting one is a release that pins it with its maximum. The file is hashed before
    ``torch.load`` (``weights_only=True``) reads it.

    ``device=None`` is cuda, else mps, else cpu (upstream's order). An explicit device is the only one used: unlike
    upstream's ``infer_image``, which sends its input to cuda or mps whatever device the model is on, :meth:`infer`
    sends it to the model's device.

    Raises ``ValueError`` for an unknown encoder before touching any file, ``ImportError`` naming what to install,
    and :class:`CheckpointMismatchError`.
    """

    def __init__(self, encoder=DEFAULT_ENCODER, *, checkpoint=None, device=None, cache_dir=None):
        ck = _checkpoint(encoder)
        torch = _torch()
        cv2 = _cv2()
        if checkpoint is None:
            path = fetch_checkpoint(encoder, cache_dir=cache_dir)
        elif cache_dir is not None:
            raise ValueError('cache_dir applies only to the download; a checkpoint path was given')
        else:
            path = verify_checkpoint(checkpoint, encoder)
        vendored = _vendored()
        self.encoder = encoder
        self.device = _resolve_device(torch, device)
        model = vendored.DepthAnythingV2(**MODEL_CONFIGS[encoder], max_depth=MAX_DEPTH_M)
        model.load_state_dict(torch.load(path, map_location='cpu', weights_only=True))
        self.model = model.to(self.device).eval()
        self._torch, self._cv2, self._transform = torch, cv2, vendored.transform
        import torchvision

        from . import __version__
        self.provenance = {
            'encoder': encoder, 'dataset': DATASET, 'max_depth_m': MAX_DEPTH_M, 'input_size': INPUT_SIZE,
            'checkpoint_revision': ck.revision, 'checkpoint_sha256': ck.sha256, 'upstream_commit': UPSTREAM_COMMIT,
            'package_version': __version__, 'torch': torch.__version__,
            'torchvision': torchvision.__version__, 'cv2': cv2.__version__,
            'device': str(self.device), 'xformers': vendored.xformers,
        }

    def infer(self, image, *, color_order) -> np.ndarray:
        """Metric depth for every pixel of ``image``: an (H, W) float32 array in metres.

        ``image`` is H x W x 3 uint8. ``color_order`` is required, ``'RGB'`` or ``'BGR'``: an array carries no channel
        order, every image this package renders is RGB, and upstream's entry point takes BGR, so a default would hand
        one of the two consumers the other's convention (a missed flip moves the centre depth by a median 0.26 m,
        with no error). The preprocessing is upstream's ``image2tensor``, built from upstream's own transforms, and
        the output is upstream's bilinear upsample to (H, W); on the CPU it equals ``infer_image`` bit for bit.
        """
        torch, cv2, t = self._torch, self._cv2, self._transform
        if color_order not in COLOR_ORDERS:
            raise ValueError('color_order must be %r or %r, not %r' % (COLOR_ORDERS + (color_order,)))
        if (not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3
                or 0 in image.shape):
            raise ValueError('image must be an H x W x 3 uint8 array, not %s' % (
                '%s %r' % (image.dtype, image.shape) if isinstance(image, np.ndarray) else type(image).__name__))
        h, w = image.shape[:2]
        # Upstream: cv2.cvtColor(raw_image, cv2.COLOR_BGR2RGB) / 255.0, then Compose([Resize, NormalizeImage,
        # PrepareForNet]) with these settings (dpt.py, image2tensor). tests/test_mono_depth_torch.py holds the two equal.
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB) if color_order == 'BGR' else image
        sample = {'image': rgb / 255.0}
        for step in (t.Resize(width=INPUT_SIZE, height=INPUT_SIZE, resize_target=False, keep_aspect_ratio=True,
                              ensure_multiple_of=14, resize_method='lower_bound',
                              image_interpolation_method=cv2.INTER_CUBIC),
                     t.NormalizeImage(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
                     t.PrepareForNet()):
            sample = step(sample)
        x = torch.from_numpy(sample['image']).unsqueeze(0).to(self.device)
        with torch.no_grad():
            depth = self.model(x)
            depth = torch.nn.functional.interpolate(depth[:, None], (h, w), mode='bilinear', align_corners=True)[0, 0]
        return depth.cpu().numpy()

    def depth_at_centre(self, image, *, color_order) -> float:
        """:func:`centre_depth_m` of :meth:`infer`: the depth the crop rule reads, in metres."""
        return centre_depth_m(self.infer(image, color_order=color_order))
