"""A panorama's tilt measured from the image itself, with GeoCalib (#270 PR A).

Where a pano's rig pose is missing or wrong (Mapillary's placeholder poses, a fallen rig, a photosphere), the image
still shows which way is up. This module renders four level-ish perspective views of an equirect, asks GeoCalib
(Veicht et al., ECCV 2024) for each view's gravity direction and its uncertainty, and combines them into one
estimate of world up in the pano's own frame.

Ported from sidewalk-auto-labeler's ``scripts/image_tilt_study.py`` at :data:`STUDY_COMMIT` (its PR 226), GeoCalib
path only; the study's line-lean estimator is not ported. The algorithm, unchanged:

* **Views.** Four square pinhole views, 512 px, 90 degree field of view, at headings 0, 90, 180 and 270, rendered
  with this package's :func:`geometry.render_view` (the study used its own ``cv2.remap`` sampler; the two differ by
  at most one grey level, tests/test_image_tilt.py test 6). The pano is box-reduced once, by
  ``geometry.View(0, 0, 90, 512, 512).reduction_factor(W)`` (k = 1 / 3 / 5 / 8 / 10 at widths 2048 / 5760 / 8192 /
  13312 / 16384), and all 40 views are sampled from that.
* **Combining.** Each view's up is rotated into the frame and the four are combined by :func:`combine_ups`: a
  medoid start, rejection of views more than 3 sigma (floored at 2 degrees) off, an inverse-variance mean, and the
  sigma inflated by the reduced chi-square when the views disagree.
* **Two passes.** GeoCalib, like most upright models, reads a scene turned 90 or 180 degrees as nearly upright,
  so pass 1 measures the pano in each of nine candidate frames (:data:`CANDIDATE_FRAMES`: level, 45 degrees toward
  four headings, 90 degrees toward four more) and keeps the one with the lowest mean per-view sigma. Pass 2
  re-measures in the frame pass 1 levelled, so a large tilt is measured as a small residual. Each frame is the
  minimal rotation taking level to its up (:func:`rotation_taking`), never one built from pitch and roll: that one is
  twisted 45 degrees at the 90 degree candidates, which changes what the model sees.

Conventions: pano_pose's RFU frame throughout (right, forward, up; the equirect's centre column is forward). An
estimate is world up as a unit vector in that frame, ``TiltEstimate.up_rfu``; level is (0, 0, 1). ``tilt_deg`` is
the angle from level and ``direction_deg`` the bearing toward which world up leans, in (-180, 180]: the
rig-horizontal direction at that bearing sits ``tilt_deg`` above the gravity horizon (tests/test_image_tilt.py
test 3). ``pitch_deg``/``roll_deg`` are
pano_pose's (:func:`pano_pose.pose_from_up`) and ill-conditioned near 90 degrees of pitch. GeoCalib's own camera
frame (right, down, forward; level up (0, -1, 0)) is converted in one place, :func:`camera_up_to_rfu`.

What a failed model call means (a departure from the study, provisional pending Jon's decision J4 on issue 270): a
view whose sigma is exactly 0 (upstream returns 0 when its eigenvalue step fails; the study then gave that view the
highest weight) or not finite counts as 90 degrees; a view whose up is not finite is left out of the combination; a
frame whose call raises, or has no finite view, is dropped; no surviving frame, or any failure in pass 2, raises
:class:`TiltEstimationError`. ``TiltEstimate.failures`` counts each.

There is no threshold here: whether 8 or 10 degrees is "tilted" waits for a larger tilted sample.

The numpy core (:func:`estimate_tilt`) takes the model as one function, ``calibrate(views) -> (up_cam, sigma_roll,
sigma_pitch)``: views a (4, 512, 512, 3) uint8 RGB batch, up_cam (4, 3) in GeoCalib's camera frame and the two
uncertainties (4,) in radians, GeoCalib's raw outputs. :class:`TiltEstimator` supplies the GeoCalib one and needs
the ``[tilt]`` extra, GeoCalib itself and OpenCV (docs/geometry.md, "Tilt from the image"). This module imports on
the base install: torch and GeoCalib are imported inside functions, and ``sidewalk_panorama_tools`` never imports
it. Python 3.9 grammar.

Usage::

    import numpy as np
    from PIL import Image
    from sidewalk_panorama_tools.image_tilt import TiltEstimator

    estimator = TiltEstimator()                    # the pinned weights, fetched once and hashed every load
    pano = np.asarray(Image.open("pano.jpg").convert("RGB"))
    est = estimator.estimate(pano)
    est.tilt_deg, est.direction_deg, est.sigma_deg, est.up_rfu
"""

import math
from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

import pano_pose

from . import geometry

VIEW_YAWS = (0.0, 90.0, 180.0, 270.0)
VIEW_SIZE_PX = 512              # a 90 degree view of a 2048-wide equirect is 512 px
VIEW_FOV_DEG = 90.0
FOCAL_PX = (VIEW_SIZE_PX / 2) / math.tan(math.radians(VIEW_FOV_DEG) / 2)   # GeoCalib's focal prior, as the study wrote it

#: Pass 1's frames, (tilt_deg, direction_deg) of the up each one levels, in the study's order (ties go to the first).
CANDIDATE_FRAMES = ((0.0, 0.0), (45.0, 0.0), (45.0, 90.0), (45.0, 180.0), (45.0, 270.0),
                    (90.0, 45.0), (90.0, 135.0), (90.0, 225.0), (90.0, 315.0))

REJECT_SIGMA = 3.0              # a view more than this many of its own sigmas off is dropped ...
REJECT_FLOOR_DEG = 2.0          # ... with its sigma floored at this for the test
SIGMA_FLOOR_DEG = 0.1           # no view is weighted as surer than this
FAILED_VIEW_SIGMA_DEG = 90.0    # the sigma of a view whose own was 0 or not finite

LEVEL_UP_RFU = np.array([0.0, 0.0, 1.0])

#: The study this ports: sidewalk-auto-labeler scripts/image_tilt_study.py.
STUDY_COMMIT = 'e959f9a8d71f84ddbe84d58749e171a8624a395f'
#: Changes whenever a change here could move an estimate.
ESTIMATOR_REVISION = 'sidewalk-panorama-tools/image_tilt/1'

GEOCALIB_REPO = 'https://github.com/cvg/GeoCalib'
GEOCALIB_COMMIT = '1dedb29f94fc11b896c5f572005978aeebccd67f'
GEOCALIB_INSTALL = 'pip install --no-deps "geocalib @ git+%s@%s"' % (GEOCALIB_REPO, GEOCALIB_COMMIT)
WEIGHTS_URL = 'https://github.com/cvg/GeoCalib/releases/download/v1.0/geocalib-pinhole.tar'
WEIGHTS_SIZE = 116074121
WEIGHTS_SHA256 = '86d6aeacd8bbd974c59ce39f61854e00d36911c732ad89be471476fd708722ac'
#: torch.load defaults to weights_only=True from 2.6, and upstream's loader passes no weights_only.
MIN_TORCH = (2, 6)


class TiltEstimationError(RuntimeError):
    """No estimate: every pass-1 frame failed, or pass 2 did."""


class _EmptyFrame(Exception):
    """A frame whose model call returned no usable view."""


# ---------------------------------------------------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------------------------------------------------

def _unit(v):
    v = np.asarray(v, dtype=float)
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def _angle_deg(a, b):
    """Angle between unit vectors (or row-wise between stacks), degrees."""
    return np.degrees(np.arccos(np.clip(np.sum(_unit(a) * _unit(b), axis=-1), -1.0, 1.0)))


def _rodrigues(axis, angle_rad):
    k = _unit(axis)
    K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    return np.eye(3) + math.sin(angle_rad) * K + (1 - math.cos(angle_rad)) * (K @ K)


def rotation_taking(a, b):
    """The minimal rotation G with ``G @ a = b`` (a, b normalised first); the study's, frame-independent.

    >>> np.allclose(rotation_taking([0, 0, 1], [0, 1, 0]) @ [0, 0, 1], [0, 1, 0])
    True
    """
    a, b = _unit(a), _unit(b)
    ax = np.cross(a, b)
    s = np.linalg.norm(ax)
    if s < 1e-12:
        if np.dot(a, b) > 0:
            return np.eye(3)
        perp = np.cross(a, [1.0, 0, 0]) if abs(a[0]) < 0.9 else np.cross(a, [0, 0, 1.0])
        return _rodrigues(perp, math.pi)
    return _rodrigues(ax / s, math.atan2(s, float(np.dot(a, b))))


def up_from_tilt(tilt_deg, direction_deg):
    """The RFU unit up leaning ``tilt_deg`` from level toward bearing ``direction_deg``: pano_pose's
    ``direction_rfu(direction, 90 - tilt)``, written as the study wrote it so the frames match it bit for bit."""
    t, d = math.radians(tilt_deg), math.radians(direction_deg)
    return np.array([math.sin(t) * math.sin(d), math.sin(t) * math.cos(d), math.cos(t)])


def tilt_and_direction(up_rfu):
    """(tilt_deg, direction_deg) of an RFU up: 90 minus its elevation, and its bearing in (-180, 180] (pano_pose's
    ``bearing_elevation``). The direction is meaningless for a tilt near 0.

    >>> [round(v, 6) for v in tilt_and_direction(up_from_tilt(10.0, 90.0))]
    [10.0, 90.0]
    """
    b, el = pano_pose.bearing_elevation(up_rfu)
    return 90.0 - el, b


def candidate_frame(tilt_deg, direction_deg):
    """The frame that levels the up (tilt, direction): ``C`` with ``C @ level = up_from_tilt(tilt, direction)``,
    mapping frame vectors to pano vectors (``v_pano = C @ v_frame``); the ``tilt`` argument of render_view."""
    return rotation_taking(LEVEL_UP_RFU, up_from_tilt(tilt_deg, direction_deg))


def view_for_yaw(yaw_deg):
    """The study's view at heading ``yaw_deg``: level, 512 px square, 90 degrees."""
    return geometry.View(float(yaw_deg), 0.0, VIEW_FOV_DEG, VIEW_SIZE_PX, VIEW_SIZE_PX)


def camera_up_to_rfu(up_cam, yaw_deg):
    """GeoCalib's up for the view at ``yaw_deg``, in its camera frame (right, down, forward), as a unit RFU vector in
    the frame the view was rendered in. The one place the camera frame is converted."""
    g = _unit(up_cam)
    fwd, right, up = geometry._basis(float(yaw_deg), 0.0)
    return g[0] * right - g[1] * up + g[2] * fwd


def reduction_factor(pano_width):
    """The box factor the pano is reduced by before its views are sampled: the package's anti-aliasing rule for one
    view, ``geometry.View(0, 0, 90, 512, 512).reduction_factor(pano_width)``."""
    return view_for_yaw(0.0).reduction_factor(int(pano_width))


def render_views(pano, frame):
    """The four views of an already-reduced ``pano`` in ``frame`` (see :func:`candidate_frame`): (4, 512, 512, 3)
    uint8, in :data:`VIEW_YAWS` order. Bilinear, no further reduction."""
    return np.stack([geometry.render_view(pano, view_for_yaw(yaw), frame, antialias=False) for yaw in VIEW_YAWS])


# ---------------------------------------------------------------------------------------------------------------------
# Combining views
# ---------------------------------------------------------------------------------------------------------------------

def combine_ups(ups, sigmas_deg, reject_sigma=REJECT_SIGMA):
    """Inverse-variance mean of per-view up vectors, dropping views more than ``reject_sigma`` of their own sigma
    (floored at 2 degrees) from a robust centre: ``(up, sigma_deg, n_used)``. The study's, unchanged.

    The start is the medoid view (least summed angle to the others); then two rounds of rejection against the
    running weighted mean. Sigmas are floored at 0.1 degrees for the weights. The returned sigma is
    ``1 / sqrt(sum w)`` over the kept views, inflated by ``sqrt(chi2)`` when the reduced chi-square
    ``sum (angle / sigma)^2 / (2 (n - 1))`` exceeds 1. Two opposite views have no mean: the up comes back NaN.

    >>> u, s, n = combine_ups([up_from_tilt(5, 90)] * 3 + [up_from_tilt(40, 0)], [1, 1, 1, 1])
    >>> round(tilt_and_direction(u)[0], 6), n
    (5.0, 3)
    """
    U = _unit(np.asarray(ups, dtype=float))
    s = np.maximum(np.asarray(sigmas_deg, dtype=float), SIGMA_FLOOR_DEG)
    w = 1.0 / s ** 2
    tol = reject_sigma * np.maximum(s, REJECT_FLOOR_DEG)
    # The medoid is always within its own tolerance (angle 0), so the study's "nothing kept" guard at this step
    # cannot fire once non-finite views are left out (estimate_tilt does that); it is not carried over.
    medoid = U[int(np.argmin([_angle_deg(U, u).sum() for u in U]))]
    keep = _angle_deg(U, medoid) <= tol
    for _ in range(2):
        m = _unit((U[keep] * w[keep, None]).sum(0))
        new = _angle_deg(U, m) <= tol
        if not new.any():
            break
        keep = new
    m = _unit((U[keep] * w[keep, None]).sum(0))
    sig = 1.0 / math.sqrt(w[keep].sum())
    if keep.sum() > 1:
        chi2 = float(np.sum((_angle_deg(U[keep], m) / s[keep]) ** 2)) / (2 * (keep.sum() - 1))
        sig *= math.sqrt(max(1.0, chi2))
    return m, float(sig), int(keep.sum())


def view_sigma_deg(sigma_roll_rad, sigma_pitch_rad):
    """One view's sigma in degrees, ``sqrt((roll^2 + pitch^2) / 2)``, and why it was replaced, if it was:
    ``(sigma_deg, None)``, or ``(FAILED_VIEW_SIGMA_DEG, 'zero_sigma' | 'nonfinite_sigma')``."""
    s = math.degrees(math.sqrt((float(sigma_roll_rad) ** 2 + float(sigma_pitch_rad) ** 2) / 2.0))
    if not math.isfinite(s):
        return FAILED_VIEW_SIGMA_DEG, 'nonfinite_sigma'
    if s == 0.0:
        return FAILED_VIEW_SIGMA_DEG, 'zero_sigma'
    return s, None


def _measure_frame(views, frame, calibrate, failures):
    """One model call on a frame's views -> (up in the pano frame, sigma_deg, n_used, score), the score being the
    mean per-view sigma (lower is better). Raises whatever ``calibrate`` raises, ValueError for outputs of the wrong
    shape, and _EmptyFrame for a frame with no finite view or no mean."""
    up_cam, sr, sp = calibrate(views)
    up_cam = np.asarray(up_cam, dtype=float)
    sr = np.asarray(sr, dtype=float).reshape(-1)
    sp = np.asarray(sp, dtype=float).reshape(-1)
    n = len(VIEW_YAWS)
    if up_cam.shape != (n, 3) or sr.shape != (n,) or sp.shape != (n,):
        raise ValueError('calibrate returned shapes %r, %r, %r; expected (%d, 3), (%d,), (%d,)'
                         % (up_cam.shape, sr.shape, sp.shape, n, n, n))
    ups, sigmas, all_sigmas = [], [], []
    for k, yaw in enumerate(VIEW_YAWS):
        s, why = view_sigma_deg(sr[k], sp[k])
        if why:
            failures[why] += 1
        all_sigmas.append(s)
        if not (np.isfinite(up_cam[k]).all() and np.linalg.norm(up_cam[k]) > 0):
            failures['nonfinite_up'] += 1
            continue
        ups.append(camera_up_to_rfu(up_cam[k], yaw))
        sigmas.append(s)
    if not ups:
        raise _EmptyFrame('no view of this frame has a finite up')
    with np.errstate(invalid='ignore', divide='ignore'):
        up, sigma, used = combine_ups(ups, sigmas)
    if not np.isfinite(up).all():
        raise _EmptyFrame('the views of this frame have no mean (opposite ups)')
    return _unit(frame @ up), sigma, used, float(np.mean(all_sigmas))


# ---------------------------------------------------------------------------------------------------------------------
# The estimate
# ---------------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class TiltEstimate:
    """One pano's tilt. ``up_rfu`` is the result; everything else describes it.

    * ``up_rfu``: world up, unit, in the pano's RFU frame; ``tilt_deg``, ``direction_deg`` from it
      (:func:`tilt_and_direction`), and ``pitch_deg``/``roll_deg`` (properties; pano_pose's sign, ill-conditioned near
      90 degrees of pitch: roll's error grows as 1 / cos(pitch), 6.4x at 81 degrees).
    * ``sigma_deg``, ``views_used``: pass 2's combined 1-sigma and how many of its four views it kept.
    * ``search_frame``: the pass-1 candidate (tilt, direction) that won; ``frame_scores``: each candidate's mean
      per-view sigma, None for a frame that failed; ``pass1_up_rfu``, ``pass1_sigma_deg``, ``pass1_views_used``: the
      winning frame's own estimate, before pass 2.
    * ``reduction_factor``: the box factor the pano was reduced by; ``failures``: counts of each failure path
      (``zero_sigma``, ``nonfinite_sigma``, ``nonfinite_up``, ``frame_raised``, ``frame_empty``) over all ten calls;
      ``model``: the model record (GeoCalib commit, weights sha256, estimator revision, ...), None for a caller's
      own ``calibrate``.
    """
    up_rfu: Tuple[float, float, float]
    tilt_deg: float
    direction_deg: float
    sigma_deg: float
    views_used: int
    search_frame: Tuple[float, float]
    frame_scores: Tuple[Optional[float], ...]
    pass1_up_rfu: Tuple[float, float, float]
    pass1_sigma_deg: float
    pass1_views_used: int
    reduction_factor: int
    failures: dict
    model: Optional[dict]

    @property
    def pitch_deg(self):
        return pano_pose.pose_from_up(self.up_rfu)[0]

    @property
    def roll_deg(self):
        return pano_pose.pose_from_up(self.up_rfu)[1]


def _check_pano(pano):
    if not (isinstance(pano, np.ndarray) and pano.dtype == np.uint8 and pano.ndim == 3 and pano.shape[2] == 3
            and 0 not in pano.shape):
        raise ValueError('pano must be an H x W x 3 uint8 RGB array, not %s' % (
            '%s %r' % (pano.dtype, pano.shape) if isinstance(pano, np.ndarray) else type(pano).__name__))


def estimate_tilt(pano, calibrate, *, model=None):
    """World up of an equirect ``pano`` (H x W x 3 uint8 RGB, rig frame), measured with ``calibrate`` (the module
    docstring's seam): a :class:`TiltEstimate`. ``model`` is recorded in the estimate as given.

    Reduces the pano once (:func:`reduction_factor`), measures it in each of the nine :data:`CANDIDATE_FRAMES` and
    keeps the frame with the lowest mean per-view sigma (the first on a tie), then measures again in the frame that
    levels that estimate. Ten model calls. Raises :class:`TiltEstimationError` when no frame survives pass 1 or pass
    2 fails, ValueError for a pano that is not RGB uint8.
    """
    _check_pano(pano)
    k = reduction_factor(pano.shape[1])
    reduced = geometry.box_reduce(pano, k)
    failures = {'zero_sigma': 0, 'nonfinite_sigma': 0, 'nonfinite_up': 0, 'frame_raised': 0, 'frame_empty': 0}
    best, scores = None, []
    for i, (tilt, direction) in enumerate(CANDIDATE_FRAMES):
        C = candidate_frame(tilt, direction)
        try:
            up, sigma, used, score = _measure_frame(render_views(reduced, C), C, calibrate, failures)
        except _EmptyFrame:
            failures['frame_empty'] += 1
            scores.append(None)
            continue
        except Exception:  # noqa: BLE001 -- any failure of the model call drops this frame (J4)
            failures['frame_raised'] += 1
            scores.append(None)
            continue
        scores.append(score)
        if best is None or score < best[0]:
            best = (score, up, sigma, used, i)
    if best is None:
        raise TiltEstimationError('no candidate frame gave an estimate (failures: %r)' % (failures,))
    _, up1, sigma1, used1, i1 = best
    G = rotation_taking(LEVEL_UP_RFU, up1)
    try:
        up, sigma, used, _ = _measure_frame(render_views(reduced, G), G, calibrate, failures)
    except Exception as e:  # noqa: BLE001 -- pass 2 has no fallback
        raise TiltEstimationError('pass 2 failed: %s: %s' % (type(e).__name__, e)) from e
    tilt, direction = tilt_and_direction(up)
    return TiltEstimate(
        up_rfu=tuple(float(x) for x in up), tilt_deg=float(tilt), direction_deg=float(direction),
        sigma_deg=float(sigma), views_used=int(used), search_frame=CANDIDATE_FRAMES[i1],
        frame_scores=tuple(scores), pass1_up_rfu=tuple(float(x) for x in up1), pass1_sigma_deg=float(sigma1),
        pass1_views_used=int(used1), reduction_factor=int(k), failures=failures, model=model)
