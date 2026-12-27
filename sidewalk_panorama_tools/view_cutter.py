"""Cut a flat camera view out of a stored panorama, safely: the one call for a store file (#273, part of #222).

The projection is :mod:`sidewalk_panorama_tools.geometry`'s, both ways; there is no second copy of it here.
This module adds what a *store file* needs before that projection is true:

* **The recorded size is required.** Some store files are the top-left corner of their pano: a 13312x6656 JPEG
  of a pano recorded at 16384x8192 is 26x13 of its 32x16 tiles (#274). It is 2:1 and opens cleanly, but read as a
  whole sphere it puts every view at the wrong heading and pitch, with no error. A 13312x6656 file of a pano
  recorded at 13312x6656 is whole. The file's size cannot tell them apart, so the record decides, and it is
  trusted (see the warning below).
* **That one truncation is padded**: the file is placed at (0, 0) of a black frame of the recorded size, so
  every point is where the projection expects it. What it lacks is 112.5 to 180 deg right of the centre column
  and everything more than 56.25 deg below the horizon.
* **Every view says how much of it is missing**, pixel by pixel, and one that lacks too much is refused.
* **Anything else is refused by type**, all of them :class:`~sidewalk_panorama_tools.store.UnusablePano`:

  ============================ ==============================================================================
  ``store.PanoDimsMismatch``   the file is another size than the recorded one, and not the known truncation. A
                               half-size copy too: one made from a truncated file has the size of one made from
                               a whole file
  :class:`NotEquirect`         the recorded size is not 2:1, so it is not a whole sphere
  :class:`PanoUnreadable`      the bytes are not a JPEG that decodes
  :class:`TooMuchMissing`      this view lies mostly in the part a truncated file lacks
  ============================ ==============================================================================

  A missing or unreachable file raises the file system's own ``OSError``: that may pass, so it is not a verdict
  on the pano. A recorded size that is absent or not a number is a plain ``ValueError``.

.. warning::
   **A wrong recorded size aims the view wrongly, in both directions, with no error.** The record is compared with
   the file's size, never with the picture:

   * a whole 13312x6656 file recorded at 16384x8192 is padded as if truncated: ``truncated`` is True, the missing
     share looks believable, and a view at (0, 0) is centred 41.5 deg right of and 20.8 deg below the true centre;
   * a truncated file recorded at 13312x6656 is taken as whole, and nothing is marked missing.

   Known cases, in docs/ops.md: panos whose refetch ended ``frame_shrank`` (Google serves 13312x6656 under a
   16384x8192 record; ``refetch_panos.py --recover-truncated`` keeps their files), and "A GSV pano refused for a
   frame disagreement" (the app's record is not a frame Google serves).

   What to do: pass the pano's current record, never the file's own size or a default; leave out the panos those
   two logs name until their record is corrected; and where a wrong aim matters, look at some views cut from panos
   with ``truncated`` True, or leave those panos out. That does not find the second case, which looks whole.

Nor does the size show damage inside a file of the right size (docs/ops.md's black-band sweep looks for some).

Usage::

    from sidewalk_panorama_tools.geometry import View, view_px_to_pano_px
    from sidewalk_panorama_tools.store import UnusablePano, pano_path
    from sidewalk_panorama_tools.view_cutter import cut_view, load_pano

    try:
        pano = load_pano(pano_path(store, pano_id, city=city), recorded_width, recorded_height)
        cut = cut_view(pano, View(yaw_deg=0, pitch_deg=-30, fov_h_deg=90, width=1024, height=1024))
    except UnusablePano as e:
        ...                                    # skip and count; str(e) says why
    cut.image                                  # (1024, 1024, 3) uint8
    cut.missing_share                          # 0.0 for a whole pano
    view_px_to_pano_px(x, y, cut.view, pano.width, pano.height, cut.tilt)    # a view pixel, back in the pano

A label's view is ``geometry.label_view``'s ``(view, tilt)``. numpy and Pillow only; a torch consumer renders
``pano.pixels`` with ``torch_geometry`` and takes the mask from :func:`missing_pixels`.
"""

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

from . import geometry
from .store import PanoDimsMismatch, UnusablePano, _frame_dimension, read_pano

__all__ = ['DEFAULT_MAX_MISSING', 'TRUNCATED_FRAMES', 'Cut', 'NotEquirect', 'PanoFrame', 'PanoUnreadable',
           'TooMuchMissing', 'cut_view', 'frame_pano', 'load_pano', 'missing_pixels']

#: File size -> the recorded size it is known to be the top-left corner of. One pair, on purpose: 13:16 also relates
#: genuine sizes one zoom level down, and only this pair was found on the store and explained (#274).
TRUNCATED_FRAMES = {(13312, 6656): (16384, 8192)}

#: The largest missing share :func:`cut_view` accepts unless told otherwise: the limit sidewalk-auto-labeler's
#: NoSidewalk renders used (its #238).
DEFAULT_MAX_MISSING = 0.25

#: How far from 2:1 a recorded size may be (sidewalk-ai-api's and sidewalk-validator-ai's figure).
MAX_ASPECT_ERROR = 0.01


class NotEquirect(UnusablePano):
    """The pano's recorded size is not 2:1, so it is not a whole sphere and no view of it can be aimed."""


class PanoUnreadable(UnusablePano, OSError):
    """The file was read, but its bytes do not decode to an image. Also an ``OSError``, as ``read_pano`` raises."""


class TooMuchMissing(UnusablePano):
    """A view with more missing imagery than the caller accepts. ``share`` is the missing share of its pixels."""

    def __init__(self, share, limit):
        self.share = share
        self.limit = limit
        super().__init__('%.1f%% of the view is imagery the truncated file lacks (limit %.1f%%)'
                         % (100 * share, 100 * limit))

    def __reduce__(self):       # rebuilt from the arguments, not the message: a process pool pickles it
        return type(self), (self.share, self.limit)


@dataclass(frozen=True, eq=False)
class PanoFrame:
    """A panorama in its whole 2:1 frame. ``covered`` is the (width, height), from the top left, that holds
    imagery; the rest of ``pixels`` is black filler. For a whole pano it is the frame's own size."""
    pixels: np.ndarray
    covered: Tuple[int, int]

    @property
    def width(self) -> int:
        return self.pixels.shape[1]

    @property
    def height(self) -> int:
        return self.pixels.shape[0]

    @property
    def truncated(self) -> bool:
        return self.covered != (self.width, self.height)


@dataclass(frozen=True, eq=False)
class Cut:
    """One view: ``image`` in the pano's dtype, ``missing`` (height, width) bool, True where any of a pixel's
    value came from filler, and the ``view`` and ``tilt`` it was cut with, for the inverse."""
    image: np.ndarray
    missing: np.ndarray
    view: geometry.View
    tilt: Optional[np.ndarray]

    @property
    def missing_share(self) -> float:
        return float(self.missing.mean())


def _recorded_size(recorded_width, recorded_height):
    size = (_frame_dimension(recorded_width), _frame_dimension(recorded_height))
    if min(size) < 1 or abs(size[0] / size[1] - 2.0) >= MAX_ASPECT_ERROR:
        raise NotEquirect('recorded at %dx%d, which is not 2:1: not a whole panorama' % size)
    return size


def _is_known_truncation(stored, recorded):
    return TRUNCATED_FRAMES.get(stored) == recorded


def frame_pano(pixels, recorded_width, recorded_height, path='<array>') -> PanoFrame:
    """An already decoded store image, (H, W[, C]), in the frame its pano is recorded at. ``path`` only names it
    in an error. A whole image is used as it is, not copied; the known truncation is copied into a black frame."""
    recorded = _recorded_size(recorded_width, recorded_height)
    pixels = np.asarray(pixels)
    stored = (pixels.shape[1], pixels.shape[0])
    if stored == recorded:
        return PanoFrame(pixels, stored)
    if not _is_known_truncation(stored, recorded):
        raise PanoDimsMismatch(path, recorded, stored)
    frame = np.zeros((recorded[1], recorded[0]) + pixels.shape[2:], pixels.dtype)
    frame[:stored[1], :stored[0]] = pixels
    return PanoFrame(frame, stored)


def load_pano(path, recorded_width, recorded_height) -> PanoFrame:
    """Read a store JPEG as RGB in the frame its pano is recorded at (Project Sidewalk's ``pano_data`` size, or a
    label's ``pano_width``/``pano_height``). The size is checked on the header, so a refusal decodes nothing.
    ``store.read_pano``'s note on ``raise_decompression_bomb_ceiling`` applies."""
    from PIL import Image
    recorded = _recorded_size(recorded_width, recorded_height)
    try:
        try:
            image = read_pano(path, *recorded)
        except PanoDimsMismatch as e:
            if not _is_known_truncation(e.stored, recorded):
                raise
            image = read_pano(path, *e.stored)
    except Image.DecompressionBombError as e:
        raise PanoUnreadable(str(e)) from e
    except OSError as e:
        if e.errno is not None:     # the file system's: missing, unreachable, not permitted
            raise
        raise PanoUnreadable('%s: %s' % (path, e)) from e
    with image:
        pixels = np.asarray(image.convert('RGB'))
    return frame_pano(pixels, *recorded, path=path)


def missing_pixels(pano: PanoFrame, view: geometry.View, tilt: Optional[np.ndarray] = None) -> np.ndarray:
    """(height, width) bool: the view's pixels whose value takes anything from a truncated pano's filler.

    Sampled as the image is, anti-aliasing included, so it also marks the blended edge pixels, and the line where
    the filler at the right edge meets column 0 (the pano's own seam)."""
    if not pano.truncated:
        return np.zeros((view.height, view.width), bool)
    return _missing(pano, view, *geometry.sampling_grid(view, tilt, pano.width, pano.height))


def _missing(pano, view, sx, sy):
    k = view.reduction_factor(pano.width)
    cols, rows = pano.width // k, pano.height // k      # the box-reduced pano, as sample_grid samples it
    # The covered part is a rectangle, so it is one row of columns times one column of rows, not a whole mask.
    x_ok = (np.arange(cols) + 1) * k <= pano.covered[0]
    y_ok = (np.arange(rows) + 1) * k <= pano.covered[1]
    middle = np.full(sx.shape, 0.5)
    from_x = geometry.sample_bilinear(x_ok[None, :].astype(np.float64), sx * (cols / pano.width), middle)
    from_y = geometry.sample_bilinear(y_ok[:, None].astype(np.float64), middle, sy * (rows / pano.height))
    return from_x * from_y < 1.0 - 1e-9


def cut_view(pano: PanoFrame, view: geometry.View, tilt: Optional[np.ndarray] = None,
             max_missing: float = DEFAULT_MAX_MISSING) -> Cut:
    """Cut ``view`` out of ``pano``: ``geometry.render_view`` with the same ``tilt``, byte for byte, plus the
    missing pixels. Raises :class:`TooMuchMissing`, before rendering, when their share is over ``max_missing``
    (0 accepts only a complete view, 1 anything)."""
    if not 0.0 <= max_missing <= 1.0:
        raise ValueError('max_missing is a share from 0 to 1, not %r' % (max_missing,))
    if view.width < 1 or view.height < 1:
        raise ValueError('a view is at least 1x1, not %rx%r' % (view.width, view.height))
    geometry._check_fov(view.fov_h_deg)
    sx, sy = geometry.sampling_grid(view, tilt, pano.width, pano.height)
    missing = _missing(pano, view, sx, sy) if pano.truncated else np.zeros(sx.shape, bool)
    share = float(missing.mean())
    if share > max_missing:
        raise TooMuchMissing(share, max_missing)
    image = geometry.sample_grid(pano.pixels, sx, sy, view.reduction_factor(pano.width))
    return Cut(image, missing, view, tilt)
