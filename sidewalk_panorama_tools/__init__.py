"""Project Sidewalk panorama geometry, installable (docs/geometry.md).

Eleven modules:

* :mod:`sidewalk_panorama_tools.geometry` - a perspective (gnomonic) view of a label from its
  equirectangular panorama, with rig-tilt correction. :func:`~sidewalk_panorama_tools.geometry.label_view`
  is the one call a consumer makes.
* :mod:`sidewalk_panorama_tools.pose` - the #54 frames and the measured pose sign. It re-exports the
  repo-root module ``pano_pose`` (installed beside this package), which stays the one definition.
* :mod:`sidewalk_panorama_tools.store` - the pano store's layout (``<store>/<city>/<id[:2]>/<id>.jpg``, its
  ``.depth.npz`` and ``.w<N>.jpg`` display copy), the one store walker, the JPEG header reader, and
  :func:`~sidewalk_panorama_tools.store.read_pano`, which refuses a stored pano whose frame is not the
  label's (:class:`~sidewalk_panorama_tools.store.PanoDimsMismatch`) before decoding it.
* :mod:`sidewalk_panorama_tools.view_cutter` - a view cut from a store file: the pano's recorded size is required,
  the one known truncation (13312x6656 of 16384x8192) is padded back into its frame, each view reports its missing
  pixels, and any other file is refused by type (:class:`~sidewalk_panorama_tools.store.UnusablePano`).
* :mod:`sidewalk_panorama_tools.ps_math` - the Project Sidewalk front end's click and POV math
  (``calculatePovIfCentered``, ``calculatePanoXYFromPov`` and its inverse, ``get3dFov``) and the label
  distance blend, ported once (``reports/scripts/pov_replay.py`` re-exports it).
* :mod:`sidewalk_panorama_tools.labels` - validation-vote arithmetic with every policy explicit:
  ``label_uid`` (the ``city:label_id`` key), ``vote_counts`` (human-only by default), ``majority`` (a required
  tie policy) and ``is_validated`` (required thresholds).
* :mod:`sidewalk_panorama_tools.gsv_tiles` - optional (the ``[gsv]`` extra): the GSV tile fetcher the nightly
  scraper runs - the zoom probe, the frame check and the cbk fan-out and stitch, with Google's refusals
  classified. ``fetch_equirect`` is the one call (``fetch_equirect_async`` inside an event loop). Never
  imported here, so the base install needs no network stack.
* :mod:`sidewalk_panorama_tools.torch_geometry` - optional (the ``[torch]`` extra): the same sampling grid
  built with torch on any device, and the ``grid_sample`` normalization for a wrap-padded pano.
* :mod:`sidewalk_panorama_tools.mono_depth` - the ``6100 / depth`` crop rule (numpy only; the pixel crop needs
  OpenCV) and, with the ``[depth]`` extra, :class:`~sidewalk_panorama_tools.mono_depth.DepthEstimator`: Depth
  Anything V2 metric depth from pinned checkpoints, with upstream's model code vendored in ``_vendor/``. Never
  imported here.
* :mod:`sidewalk_panorama_tools.review_sheet` - one self-contained HTML page of image cards to rate (verdict
  buttons, notes, a zoom view, browser storage, a JSON export), standard library only; its page template and
  scripts are package data in ``_review_sheet/``. Never imported here. See ``docs/review-sheet.md``.
* :mod:`sidewalk_panorama_tools.image_tilt` - a panorama's tilt measured from the image itself (numpy; the model
  needs the ``[tilt]`` extra, GeoCalib at a pinned commit and OpenCV): ``TiltEstimator`` returns world up in the
  pano's frame, ported from the auto-labeler's tilt study. Never imported here.

Usage::

    pip install "sidewalk-panorama-tools @ git+https://github.com/ProjectSidewalk/sidewalk-panorama-tools@<tag>"

    from sidewalk_panorama_tools.geometry import label_view, render_view
    view, tilt = label_view(x_norm, y_norm, fov_h_deg=90.0, size=512, camera_pitch=1.8)
    crop = render_view(pano, view, tilt)
"""

__version__ = '1.7.0'
