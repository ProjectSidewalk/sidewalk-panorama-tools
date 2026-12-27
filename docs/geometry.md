# The installable geometry package — `sidewalk_panorama_tools`

One shared implementation of "render a perspective (gnomonic) view of a Project Sidewalk label from its
equirectangular panorama, with rig-tilt correction", installable with pip so other projects pin it instead of
copying it. The geometry is numpy-only and has no I/O; since 1.1.0 the package also carries
[the pano store's layout](#the-pano-store--sidewalk_panorama_toolsstore), the one module that touches files, and
since 1.2.0 [the GSV tile fetcher](#fetching-a-gsv-panorama--sidewalk_panorama_toolsgsv_tiles) (one call since
1.3.0), the one that touches the network (behind the `[gsv]` extra), and since 1.4.0
[monocular depth and the depth-sized crop](#monocular-depth-and-the-crop--sidewalk_panorama_toolsmono_depth) (the model
behind the `[depth]` extra), and since 1.6.0 [a pano's tilt from the image](#tilt-from-the-image--sidewalk_panorama_toolsimage_tilt)
(GeoCalib, behind the `[tilt]` extra). Two projects use the geometry:

* **sidewalk-validator-ai**, the training pipeline, which cuts its training views with it.
* **sidewalk-ai-api**, the production API, which renders the same view of a label at inference time.

Both get identical geometry: the same view centre, the same field of view and the same tilt correction. A
model trained on one framing and served another loses accuracy without raising an error anywhere.

## Install

```bash
pip install "sidewalk-panorama-tools @ git+https://github.com/ProjectSidewalk/sidewalk-panorama-tools@<tag>"
```

Pin a tag, never a branch. The distribution installs two things: the `sidewalk_panorama_tools` package and
`pano_pose`, a top-level module. It depends on `numpy` and, since 1.1.0, `pillow` (`store.read_pano` decodes a
stored pano; the geometry modules never import it), and it needs Python 3.9 or newer. None of the
runners (`DownloadRunner.py`, `CropRunner.py`, ...) is installed; they still run from a checkout. The tile
fetcher needs the `[gsv]` extra ([below](#fetching-a-gsv-panorama--sidewalk_panorama_toolsgsv_tiles)), as the GPU
grid needs `[torch]`, the depth model `[depth]` plus your own OpenCV
([below](#monocular-depth-and-the-crop--sidewalk_panorama_toolsmono_depth)), and the tilt model `[tilt]` plus GeoCalib
and OpenCV ([below](#tilt-from-the-image--sidewalk_panorama_toolsimage_tilt)); every other module works on the base
install. Since 1.4.0 the wheel also carries upstream Depth Anything V2's model code, vendored.

## Usage

```python
import numpy as np
from PIL import Image
from sidewalk_panorama_tools.geometry import label_view, render_view, sampling_grid

pano = np.asarray(Image.open("pano.jpg").convert("RGB"))       # (H, W, 3), as stored (rig frame)
view, tilt = label_view(pano_x / pano_width, pano_y / pano_height,
                        fov_h_deg=90.0, size=512,
                        camera_pitch=label.camera_pitch)        # degrees, from the PS database; None if unknown
crop = render_view(pano, view, tilt)                            # (512, 512, 3) uint8
```

`label_view` validates its input: a finite `x` (it wraps modulo 1, because `pano_x` is periodic and real rows
carry `pano_x == pano_width` and a pixel past it), `0 <= y <= 1` (never wrapped), `0 < fov < 180`, and an
integer `size`. It returns a square view aimed at the label and the tilt matrix, which is None when there is
no pose. A bad input raises `ValueError`; a server should answer it with a 400, not a 500. `render_view`
samples bilinearly, wrapping x at the seam and clamping y at the poles. It is plain numpy on the CPU: about
1.1 s and 554 MB peak for an 8192 pano into a 2048² view, about 0.3 s of it the grid (#221 review). The
torch path below is the fast one. The two consumers must move to a new tag together, because a model
trained on one release's framing and served another's fails without an error.

**Anti-aliasing belongs to the package.** `render_view` box-reduces the pano by
`k = view.reduction_factor(W)` before sampling whenever k > 1 (`box_reduce`; pass `antialias=False` to turn
it off). The last `W % k` columns and `H % k` rows, which do not fill a block, are dropped. The reduced
pano is sampled at `sx · (W // k) / W` and `sy · (H // k) / H` (`sample_grid`), so its wrap period is its own
width and the seam is continuous even when k does not divide W. The dropped columns' angle is spread across
the width, and nothing moves by more than a reduced pixel. The reduction is done in float and rounded once, at
the end. For both current consumers, an 8192-wide pano and a 2048 px 90° view, k = 1: nothing is reduced. A
smaller output or a 16384-wide pano does reduce (a test pins both cases); at 8192, a 512 px view gives k = 5
and a 224 px view k = 11. k is judged at the equator, comparing the pano's W / 360 px per degree with the
view centre's. Towards the poles the pano's horizontal density rises by 1/cos(lat), so a steep view stays
oversampled horizontally (the #221 review measured 1.8× at −45°).

**For torch**, install the `[torch]` extra
(`pip install "sidewalk-panorama-tools[torch] @ git+https://github.com/ProjectSidewalk/sidewalk-panorama-tools@<tag>"`)
and use `sidewalk_panorama_tools.torch_geometry`. It imports torch lazily, so the package never needs it.

```python
import torch
import torch.nn.functional as F
from sidewalk_panorama_tools.torch_geometry import normalized_grid_torch, sampling_grid_torch, wrap_pad_torch

pano = ...                                   # (1, C, H, W) float tensor on the GPU, rig frame
k = view.reduction_factor(W)                 # the anti-aliasing render_view does
if k > 1:
    pano = F.avg_pool2d(pano, k)             # drops the trailing W % k, H % k, as box_reduce does
sx, sy = sampling_grid_torch(view, tilt, W, H, device=pano.device)    # full-resolution pixels, float32
grid = normalized_grid_torch(sx, sy, W, H, k=k)                       # rescales to the pooled size
crop = F.grid_sample(wrap_pad_torch(pano), grid, mode="bilinear", padding_mode="border", align_corners=False)
crop = crop.round().clamp(0, 255).to(torch.uint8)                     # pano in 0-255: round once, here
```

The last line matters for a uint8 pano. `(x * 255).byte()` truncates instead of rounding, a −0.5 LSB bias.

`sampling_grid_torch` has the same semantics as the numpy `sampling_grid`: pixel *i*'s centre is at `i + 0.5`,
x is wrapped into [0, W), and y is left for the sampler to clamp. The tilt stays the numpy 3×3 and is
converted on the way in. `normalized_grid_torch` is the wrap-padding convention: the pano (pooled, if k > 1)
is padded by one wrapped column on each side (`wrap_pad_torch`). With `Wr = W // k` and `Hr = H // k`, the
coordinates are rescaled exactly as numpy's `sample_grid` rescales them, `sxr = sx · Wr / W` and
`syr = sy · Hr / H`. Then `gx = 2 (sxr + 1) / (Wr + 2) − 1` and `gy = 2 syr / Hr − 1`. So sxr = 0.5 lands on
the first real column and sxr = Wr − 0.5 on the last. Tests check that this recipe reproduces `render_view`,
with and without a box reduction. They also check it at the seam with W = 8192, k = 11, and against numpy's
uint8 output to one LSB at k = 2. On an M1 Max the grid for a 2048² view takes 262 ms in numpy, 75 ms in
torch on the CPU, and 19 ms on MPS. In float32 the error against numpy is 1.0–1.05e-3 px of arc at
ordinary latitudes, and the test allows 2e-3 px in y and in arc length. Within 0.05° of the pole the raw x
error is 0.03–0.08 px, because there a column covers almost none of the sphere.

## The convention

Every convention here is `pano_pose.py`'s (its module docstring is the reference):

* A label's normalized point `(X, Y) = (pano_x / pano_width, pano_y / pano_height)` looks at
  `lon = (X - 0.5) * 360` (clockwise from the pano's centre column) and `lat = (0.5 - Y) * 180` (up
  positive). This is the inverse of Project Sidewalk's `calculatePanoXYFromPov`. It is resolution-independent,
  so a stored JPEG at a different resolution from the label's `pano_width` is sampled at the same point.
* Rays are unit vectors in the RFU frame (right, forward, up). A view is a pinhole camera, and `fov_h_deg` is
  always the horizontal angle. It is level unless it has a `roll_deg` (since 1.7.0), which has the pose's sign:
  **roll > 0 means left side up**, so the scene in the view turns counter-clockwise.
* A view pixel and a pano pixel convert both ways, continuous, with pixel *i*'s centre at `i + 0.5`:
  `view_px_to_pano_px(x, y, view, pano_width, pano_height, tilt)` and its inverse `pano_px_to_view_px` (NaN behind
  the camera). Pass the `tilt` the view was rendered with. At pixel centres the first is exactly the grid
  `render_view` samples; the two undo each other to better than 1e-9 px on a 16384-wide pano.
* **Tilt.** The stored `pano_x`/`pano_y` are in the level frame, because Project Sidewalk's click mapping
  ignores the rig's pose, but the stored JPEG is in the rig frame
  ([the #54 study](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/blob/master/reports/2026-09-26-tilt-error-study.md); SidewalkWebpage#4784). `tilt_matrix` takes a
  level ray into the rig frame. It is `pano_pose.rig_from_gravity` at `beta` times the pose, so it uses the
  measured sign: **pitch > 0 means the nose points down**, and a level ray at bearing b sits at rig elevation
  `lat + beta * (camera_pitch * cos b + camera_roll * sin b)`. With `camera_pitch = 3` and the default beta 0.95, a
  level ray straight ahead is at +2.85°, and one behind is at −2.85°. RampNet's crop cutter (its `VIEWER_TILT = "mm"`,
  the same formula) independently confirms the pitch sign against the HF viewport crops. Its roll sign is
  untested: no GSV row there carries a roll, as its own docstring says. So the roll sign rests on this repo's
  #54 endpoint F1. A test pins the agreement of the two formulas.
* **Beta** is the fraction of the rig tilt that leaked into the stored click. It scales the pose, as
  `pano_pose.corrected_pixel` does. On 3,518 pairs this repo measured 0.884 under the 2019 XML pose record and
  0.953 (SE 0.020) under streetlevel's modern pose record, the `.depth.npz` pose ([the cropper's tilt correction](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/blob/master/docs/cropper.md#the-tilt-correction-opt-in-191)). The package
  defaults to **0.95**, for the pose a consumer actually has: the label's `camera_pitch` database column. That
  column equals streetlevel's modern pose record exactly; sidewalk-auto-labeler#113 checked all 2,952 paired
  Gainesville labels, and Gainesville's own beta is 0.951. (PS stores no roll for GSV labels.) Beta 0, or no
  pose, means no correction.
* **Wrapping.** Angles wrap to (−180°, 180°] with `pano_pose.wrap_deg`; `geometry.wrap180` is the same
  function.

`tests/test_geometry.py` pins all of the above. That includes a synthetic rig-frame pano whose marker is drawn
at `corrected_pixel`'s point: a render with the tilt shows the marker at the centre, and an untilted render
does not. The tests also replay RampNet's committed 200-label validation sample.

## How it relates to CropRunner

`CropRunner.py` does not use this package. It cuts **equirect windows**, which are plain 3:2 rectangles of the
stored JPEG sized by its sizing rule ([Crop geometry](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/blob/master/docs/cropper.md#crop-geometry)), and with `--tilt-correction`
it moves the window's centre to the rig pixel (`pano_pose.corrected_pixel`, with beta set per pose record).
This package renders **gnomonic views**, which undo the equirect's 1/cos(latitude) horizontal stretch. It
corrects the tilt by rotating every ray rather than shifting a window, so at the same beta the centre
of a tilted `label_view` is the same rig pixel that `--tilt-correction` centres on. Both rest on the same `pano_pose`
definitions, so the sign and the frames cannot diverge.

## The pano store — `sidewalk_panorama_tools.store`

The layout every consumer of the panorama store reads, defined once. sidewalk-ai-api, RampNet and the
auto-labeler scripts each hardcoded it (#222); they pin this module instead. One directory per city, and inside
it one shard per pano, named for the id's first two characters whatever the source (base64url GSV ids,
all-digit Mapillary ids, UUID Panoramax ids):

```
<store>/<city>/<id[:2]>/<id>.jpg          the panorama, as stitched (rig frame)
<store>/<city>/<id[:2]>/<id>.depth.npz    its GSV depth artifact (docs/depth.md)
<store>/<city>/<id[:2]>/<id>.w8192.jpg    a display copy (#115): not a panorama, never cut from
```

```python
from sidewalk_panorama_tools.store import (pano_path, depth_path, walk_store_panos, jpeg_dimensions,
                                           read_pano, PanoDimsMismatch)

path = pano_path("/mnt/panostore", pano_id, city="seattle-wa")
try:
    pano = read_pano(path, expected_width=label["pano_width"], expected_height=label["pano_height"])
except PanoDimsMismatch as e:        # e.expected, e.stored: (width, height)
    ...                              # skip the label: its pano_x/pano_y are in another frame
for pano_file in walk_store_panos("/mnt/panostore/seattle-wa"):
    width, height = jpeg_dimensions(pano_file)      # header only; None for an unreadable file
```

* `shard`, `pano_path`, `depth_path`, `sidecar_path(pano_file, max_width)` build paths; pass `city=` with the
  store root, or leave it out with a city's own directory. The pano id must be a `str` of at least two
  characters, or `ValueError`: an all-digit Mapillary id is text too, so read it as `str`, never as a number.
  `is_downscaled_sidecar(name)` says whether a file is a display copy.
* **`walk_store_panos(city_dir)` is the one definition of "this file is a panorama".** Only
  `<id[:2]>/<id>.jpg` in its own shard counts. A walker that forgets the display-copy rule does not fail, it
  invents pano ids like `<id>.w8192`, so never list `*.jpg` by hand.
* `jpeg_dimensions(path)` reads `(width, height)` from the JPEG header without decoding: a 16384×8192 pano
  costs a few reads instead of 384 MB.
* **`read_pano(path, expected_width=None, expected_height=None)`** checks the header against the label's
  `pano_width`/`pano_height` and raises `PanoDimsMismatch` **before decoding** when they differ, then
  returns the loaded `PIL.Image`. It is the cropper's dims preflight (`docs/cropper.md`): a stored file whose
  frame is not the pano's, most often one stitched at the downloader's own 13312×6656 non-Seattle default before
  2022-03 ([#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274)), would put
  every label in the wrong place. The check is `jpeg_dimensions`, so a refusal never touches Pillow, and the
  expected values are read as CropRunner reads them (`int(float(x))`, so `"64.0"` is 64; a value that is not a
  positive number raises `ValueError`, never `PanoDimsMismatch`). A header over `MAX_PANO_PIXELS`
  (16384 × 8192) is refused. **Call `raise_decompression_bomb_ceiling()` once at startup** if you read 134 MP
  panos: otherwise Pillow warns on each. `read_pano` installs no per-call warnings filter, because
  `warnings.catch_warnings` rewrites process-wide state and is not thread-safe in a server. A file the file
  system will not read raises the file system's own `OSError`, errno included (`FileNotFoundError`,
  `PermissionError`, EIO, a stale NFS handle); a file that reads but is not a JPEG header raises `OSError`
  naming the path. `jpeg_dimensions` keeps returning `None` for both, because its callers are sweeps.

`CropRunner.py` makes the same comparison but does not call `read_pano`: it opens a pano once for all its
labels, checks each label's dims against the one header, and decodes lazily only when a crop is about to be
written, which a one-shot read cannot express. `downloaders/common.py` re-exports the walker, the sidecar
predicate, the header reader and the ceiling from this module, so the scraper and the consumers share them.

## Cutting a view from a store file — `sidewalk_panorama_tools.view_cutter`

`geometry.render_view` takes an array it must be able to trust to be the whole sphere. A store file may not be:
some 13312×6656 files are the top-left 26×13 tiles of a 32×16 grid, of a pano recorded at 16384×8192
([#274](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/274)). Such a file is 2:1 and opens
cleanly, and every view cut from it as if it were whole looks at the wrong place, with no error
(sidewalk-auto-labeler#238, #239). This module is the one call that handles it (#273). It holds no projection of
its own.

```python
from sidewalk_panorama_tools.geometry import View, view_px_to_pano_px
from sidewalk_panorama_tools.store import UnusablePano, pano_path
from sidewalk_panorama_tools.view_cutter import cut_view, load_pano

try:
    pano = load_pano(pano_path(store, pano_id, city=city), recorded_width, recorded_height)
    cut = cut_view(pano, View(yaw_deg=0, pitch_deg=-30, fov_h_deg=90, width=1024, height=1024))
except UnusablePano as e:
    ...                                     # skip and count; str(e) says why
cut.image, cut.missing_share                # the view, and the share of it the file does not hold
view_px_to_pano_px(x, y, cut.view, pano.width, pano.height, cut.tilt)     # a view pixel, back in the pano
```

* **`load_pano(path, recorded_width, recorded_height)`** needs the size the pano is *recorded* at (Project
  Sidewalk's `pano_data`, or a label's `pano_width`/`pano_height`). The file's own size cannot say whether a
  13312×6656 file is whole: many panos really are that size. The header is checked before anything is decoded.
  `frame_pano(pixels, recorded_width, recorded_height)` does the same for an array.
* **The known truncation is padded**: placed at (0, 0) of a black frame of the recorded size. What it lacks is
  112.5° to 180° right of the centre column, and everything more than 56.25° below the horizon.
* **`cut_view(pano, view, tilt=None, max_missing=0.25)`** returns `render_view`'s image byte for byte, plus
  `missing`, True at every pixel whose value took anything from the filler. Every other pixel equals the one a whole
  file would give. A view with more than `max_missing` missing is refused. A 90° view pitched −30° straight ahead
  lacks 14%.
* **Refusals are typed**, and all are `store.UnusablePano` (a `ValueError`):

  | Raised | When |
  |---|---|
  | `store.PanoDimsMismatch` | the file is another size than the recorded one and not the known truncation, a half-size copy included: a copy of a truncated file has the same size as a copy of a whole one |
  | `NotEquirect` | the recorded size is not 2:1 |
  | `PanoUnreadable` (also an `OSError`) | the bytes do not decode |
  | `TooMuchMissing` | this view is over `max_missing`; the pano may still be good for others |

  A missing or unreachable file raises the file system's own `OSError`, because that may pass. A recorded size that
  is absent or not a number is a plain `ValueError`. Every refusal can be pickled, so a process pool hands it back.

**A wrong recorded size aims the view wrongly, in both directions, with no error.** The record is compared with the
file's size, never with the picture:

* A whole 13312×6656 file recorded at 16384×8192 is padded as if it were truncated. `truncated` is True, the missing
  share looks believable, and a view at (0, 0) is centred 41.5° right of and 20.8° below the true centre.
* A truncated file recorded at 13312×6656 is taken as whole. Nothing is marked missing.

The known cases are in `docs/ops.md`: panos whose refetch ended
[`frame_shrank`](ops.md#recovering-truncated-files---recover-truncated) (Google serves 13312×6656 under a 16384×8192
record, and `--recover-truncated` keeps their files), and
[a GSV pano refused for a frame disagreement](ops.md#a-gsv-pano-refused-for-a-frame-disagreement) (the app's record is
not a frame Google serves).

What a caller should do: pass the pano's current record, never the file's own size or a default. Leave out the panos
those two logs name until their record is corrected. Where a wrong aim matters, look at some views cut from panos with
`truncated` True, or leave those panos out. That does not find the second case, which looks whole.

Damage inside a file of the right size is not caught either. A 1024 px view of a truncated file takes about 2.4 s on an M1 Max
in numpy once it is loaded, most of it the anti-aliasing reduction, and a 16384×8192 RGB frame is 403 MB. A torch
consumer renders `pano.pixels` with `torch_geometry` and takes the mask from `missing_pixels(pano, view, tilt)`.

**How the older cutters differ** (each run against this one on a synthetic pano, 2026-12-27). Angles are degrees
from the centre column, clockwise, and up positive, in all of them.

| Cutter | Pixel centre | Seam | Interpolation | Roll | Against this one |
|---|---|---|---|---|---|
| This package | `i + 0.5` | wraps | bilinear in float32, box-reduced first when k > 1 | > 0 is left side up | |
| auto-labeler `footway_segmentation.py`, vendored in `nosidewalk_columbus_render.py` and `ns_stretch_render.py` | same | wraps | bilinear in float64, no reduction | none | ≤ 1 grey level, on 7 values per million |
| auto-labeler `image_tilt_study.py` | same | wraps | `cv2.remap` bilinear | by matrix | ≤ 1 grey level |
| auto-labeler `tilt_review_sheet.py` | same | wraps | nearest at 2×, then Lanczos | **> 0 is right side up, the opposite sign** | ≤ 2 grey levels with the sign flipped |
| RampNet `crops.py` | same | wraps | bilinear, the caller reduces | none | identical |
| RampNet `crossview_align_48.py`, `pano_tilt.py` | same | wraps | `cv2.remap` bilinear | none | ≤ 1 grey level |
| RampNet `sam2_extent_83.py` | same | wraps | bilinear in float64 | none | ≤ 1 grey level |
| RampNet `equirect_tiling.py` | same | wraps | nearest | none | points equal; pixels up to half a pano pixel off |
| RampNet `gsv.py` (Stage 1), `download_data.py`, `validator_score_258.py` | `align_corners` | **clamps** | bilinear, then truncated | none | **about one pano row low; a view that is not square has the wrong vertical field of view** |
| sidewalk-validator-ai, sidewalk-ai-api | this package, through `torch_geometry` | | | | |

Only the auto-labeler's render workers padded truncated files; the others refuse them or do not look. `CropRunner.py`
is not in the table: its 3:2 crops are windows of the equirect, not camera views, so none is a `View`.

## The front end's click math — `sidewalk_panorama_tools.ps_math`

The projection the Project Sidewalk front end runs when it stores a label's `pano_x`/`pano_y`, ported once.
sidewalk-auto-labeler (`ps_placement.py`) and RampNet (`rampnet/crops.py`) each carried a port; they pin this.
It is numpy, vectorised, degrees in and out, and has no I/O. `reports/scripts/pov_replay.py`, where it was
written for the desk studies, now re-exports it.

| Function | What it is |
|---|---|
| `get_3d_fov(zoom)` | `get3dFov`: the viewer's field of view at a zoom (89.75° at 1, 53° at 2, 27.68° at 3) |
| `pov_if_centered(canvas_x, canvas_y, heading, pitch, zoom, canvas_width=720, canvas_height=480)` | `calculatePovIfCentered`: the POV a click would have at the canvas centre |
| `exact_depression_deg(...)` | the same click's depression below the horizon, `-pov_pitch` |
| `pano_xy_from_pov(pov_heading, pov_pitch, camera_heading, pano_width, pano_height)` | `calculatePanoXYFromPov` with evolution 179's round-then-wrap: integer pano pixels |
| `pov_from_pano_xy(pano_x, pano_y, camera_heading, pano_width, pano_height)` | its inverse, continuous. The forward map rounds, so pixel → POV → pixel is exact and POV → pixel → POV is back within one pixel (360 / `pano_width` degrees) |
| `depression_from_pano_y(pano_y, pano_height)` | the depression a stored row implies |
| `predict_blend_distance(depression_deg)` | label-latlng-estimation #3's distance: a cotangent on the camera height above `BLEND_DEG` (11.25°) of depression, a linear tail below it, capped at `DIST_CAP_M` (50 m) |

The frames, the same in every function:

* `pov_heading` is degrees **clockwise from north**, in (−180°, 180°]; `pov_pitch` is degrees, **positive up**.
* The pano raster is **heading-centred**: its centre column looks along `camera_heading` (the photographer's
  heading), so column zero is at bearing `camera_heading − 180`, and the horizon is row `pano_height / 2`.
* **Depression is positive down**: `depression = −pov_pitch`.
* There is no rig pitch or roll: the front end ignores the pose. That is #54, and what `geometry.label_view`'s
  tilt corrects.

`tests/test_ps_math.py` pins `pov_if_centered` and the unrounded `calculatePanoXYFromPov` against a line-by-line
transcription of `UtilitiesPanomarker.js` at SidewalkWebpage tag `v7.19.10`, and the round trips on a grid that
crosses the seam and both hemispheres. `viewport_view` (RampNet's on-screen view of a label) is not here; it
stays in RampNet.

## Validation votes — `sidewalk_panorama_tools.labels`

The arithmetic four consumer repos each re-derived when deciding which labels count as validated: human-only or
all votes, majority or thresholds, and what a tie means. Every policy is a required argument, so a caller
states its rule rather than inheriting one; the module makes no decision about which rule is right.

```python
from sidewalk_panorama_tools.labels import label_uid, vote_counts, majority, is_validated

props = feature["properties"]                                # one /v3/api/rawLabels feature
counts = vote_counts(props["validations"])                   # VoteCounts(agree, disagree, unsure), humans only
verdict = majority(counts, tie="none")                       # Verdict.AGREE / DISAGREE / UNSURE / NONE
keep = is_validated(counts, min_votes=2, min_agree_fraction=0.75)
key = label_uid("seattle-wa", props["label_id"])             # "seattle-wa:12327"
```

* **`label_uid(city, label_id)`** is `"<city>:<label_id>"`. `label_id` is a per-city serial, so a label
  reference without its city is incomplete, and a join keyed on `label_id` alone silently merges labels from
  different cities. The uid and `pano_id` are the only safe cross-city keys. A `label_id` below 1 (a fill
  value: every city's serial starts at 1), one that is not an integer, and a non-finite float are refused
  with `ValueError`, and so is a `city` that is not a non-empty `str` without a colon.
* **`vote_counts(validations, *, include_ai=False)`** tallies the API's `validations` array. Each element is
  `{"validation": "Agree" | "Disagree" | "Unsure", "validator_type": "Human" | "AI", "user_id": ...}` (read from
  a live Seattle response on 2026-11-05). The AI validator is excluded by default and is identified by
  `validator_type` alone, never by an account. A value outside those raises, so a new validator type is never
  silently counted as human.
* **`majority(counts, *, tie)`** compares agree with disagree; unsure abstains. `tie` is required: `"agree"`,
  `"disagree"`, `"unsure"` or `"none"`. No decisive vote at all is a tie too.
* **`is_validated(counts, *, min_votes, min_agree_fraction)`** passes a label with at least `min_votes` decisive
  votes (at least 1; any integer type, numpy's included) whose agree share `agree / decisive` is at or above the
  fraction, compared as that quotient so a share exactly on the threshold passes. The fraction is a number in
  [0, 1] (any real type, numpy's included); a `str` (`"0.5"` too), a `bool` (numpy's too) or `None` raises `ValueError`, as
  `min_votes` refuses `"2"` and `True`.

**What the API's own fields mean**, measured on that response: `agree_count`, `disagree_count` and
`unsure_count` **include the AI validator's votes** (they equal `vote_counts(..., include_ai=True)`, measured
on all 85 labels of that response), and `correct` is `majority(vote_counts(..., include_ai=True), tie="none")`:
true, false, or null on a tie. A consumer that wants human votes only must tally the array; the counts columns
cannot give it. `tests/test_labels.py` pins both on the anonymised 14 of those 85 that the committed fixture
keeps; the full response is not in the repo, so the 85-label measurement is a record, not a test.

## Fetching a GSV panorama — `sidewalk_panorama_tools.gsv_tiles`

The tile fetcher the nightly scraper runs, defined once (#222 step 2): the fan-out over Google's undocumented
`cbk?output=tile` endpoint, the two-tile zoom probe, the frame check, the stitch, and the classification of
Google's refusals. sidewalk-validator-ai, sidewalk-ai-api and RampNet each carry a copy; this module is the one to pin
instead. It needs the `[gsv]` extra (`requests`, `urllib3`, `aiohttp`, `backoff`), and importing it without the
extra raises an `ImportError` that names it:

```bash
pip install "sidewalk-panorama-tools[gsv] @ git+https://github.com/ProjectSidewalk/sidewalk-panorama-tools@<tag>"
```

**The one call** (since 1.3.0, #236):

```python
import numpy
from sidewalk_panorama_tools import gsv_tiles

stitched = gsv_tiles.fetch_equirect(pano_id, width, height)       # probe, frame check, tiles, stitch
image = stitched.image                                            # a PIL RGB image at exactly (width, height)
pixels = numpy.asarray(stitched.image)                            # H x W x 3, uint8, RGB

small = gsv_tiles.fetch_equirect(pano_id, width, height, max_width=8192)   # aspect kept, one LANCZOS resample
```

In an async handler, await the primitive instead; the sync name raises `RuntimeError` inside a running event
loop (it calls `asyncio.run`):

```python
stitched = await gsv_tiles.fetch_equirect_async(pano_id, width, height)
```

It returns `StitchedPano(image, undersized_tiles, upscaled)`, the type `fetch_pano_image` returns.
`undersized_tiles` counts tile bodies below the nominal 512 px (expected 0; a tripwire, #73). `upscaled` is true
when the returned image holds less imagery than its size says: the zoom fetched is narrower than the returned
width, so it was LANCZOS-upscaled. It never writes a file and never retries anything it raises.

**What it costs**, in URLs asked (before urllib3's retries of a 429 or 5xx on the probe and the frame check, and
backoff's retries of a failed tile): 2 for the probe + 3 for the frame check + the grid. A 16384x8192 frame at
zoom 5 is 32x16 = 512 tiles, 517 in all; 13312x6656 at zoom 5 is 26x13 = 338, 343; 16384x8192 at an explicit
`zoom=3` is 8x4 = 32, 37. No photometa request, ever.

**What it raises**, and what to do:

| Exception | When | Requests | What to do |
|---|---|---|---|
| `ValueError` | a bad `pano_id` (not a non-empty `str` of `A-Z a-z 0-9 _ -`), `width`, `height`, `zoom` or `max_width`; a frame that is not exactly 2:1, or wider than 2**15 (a frame up to the cap is accepted; one many times the pano's own size costs memory, see "What the frame check cannot see") | 0 | fix the call |
| `PhotosphereUnsupportedError` (a `ValueError`) | the id starts with `CAoS`, a user photosphere, which cbk does not serve as tiles (#223) | 0 | not fetchable here |
| `RuntimeError` | `fetch_equirect` called while an event loop runs in this thread | 0 | `await fetch_equirect_async(...)` |
| `PanoGoneError` (a `ValueError`) | the probe got tile (0, 0) exactly black on a 200 at zooms 3 and 5: cbk's answer for a retired pano, the same evidence the scraper's permanent "no imagery" verdict rests on | 2 | never retry |
| `ZoomDisagreementError` (a `ValueError`) | `zoom=5`, but the probe found the zoom-5 corner tile black and imagery at zoom 3 | 2 | `zoom=None` or `zoom=4` |
| `FrameDisagreementError` | Google serves the pano larger than `(width, height)` (3 or 4 requests) or smaller (5) | 3-5 | see below; not until the frame is corrected |
| `requests.HTTPError`, `requests.exceptions.RetryError` | a probe or frame-check tile was refused (a 403 arrives as the first, an exhausted 429 as the second) or failed | 1-5 | ask `pushback_reason(exc)`: non-`None` means stop |
| `TilePushbackError` | a tile answered 429 or 403, or landed on the interstitial; the rest of the grid is abandoned | 5 + up to `CONCURRENCY` | stop; never retry |
| `aiohttp.ClientError`, `asyncio.TimeoutError`, `requests.ConnectionError`, `requests.Timeout` | the network failed (a tile after its retries) | varies | try later |
| `StitchedPanoMostlyBlackError` | the stitch is more than half exactly black | 5 + grid | try later |
| `PIL.UnidentifiedImageError` (an `OSError`) | a 200 whose body is not an image, from the probe, the frame check or a tile | 1 or more | try later |

The three new errors pickle intact (type, attributes, message), so a fetch in a process pool hands the worker's
error back to the parent.

**`width` and `height` are required**: the pano's frame as the Project Sidewalk app records it. The probe returns
only a zoom and cannot tell a 16384-wide pano from a 13312-wide one, and this module does not ask photometa (the
scraper's `downloaders/gsv.py` does, through `streetlevel`, which stays out of the package). **`zoom`**: `None`
(the default) fetches at the probe's answer. If you have photometa's level sizes, `choose_zoom(sizes, width,
height)` picks it. Pass `zoom=4` for a five-level pano (5376x2688; the probe can only say 3 there) and for an
8192x4096 frame of a pano Google serves at 16384. A lower zoom fetches fewer tiles, and with `max_width` at or
below that level's width the output is one resample of native imagery and is not flagged `upscaled`: a 16384x8192
frame at `zoom=3, max_width=4096` is 37 requests. Only `zoom=5` against a probe of 3 is refused before the frame
check; any other explicit zoom (3, 4 or 5) goes to the frame check, which refuses a grid that is not the pano's in
either direction.

**`max_width`**: when it is below `width`, the tiles are stitched at the zoom's own frame and resampled ONCE, with
LANCZOS, to `max_width` wide and the nearest whole pixel high (aspect kept). At or above `width` nothing is
resized. A native 16384x8192 fetch still holds a 512 MiB image while it stitches (Pillow stores RGB at four bytes
a pixel), with or without `max_width`; a lower `zoom` is how to fetch less.

**When the frame is refused.** A copied fetcher with no frame check stitched the top-left corner of a pano Google
serves larger than the app's frame and returned it with nothing to show it; `fetch_equirect` refuses that
(`FrameDisagreementError`, "larger"), because a consumer has no ledger to put it in. An 8192x4096 frame of a
16384 pano: pass `zoom=4`. A 13312x6656 frame (what the app recorded for every pano before SidewalkWebpage
evolution 135, 2022-03) of a 16384 pano: no level matches, so it needs a corrected frame; the package has no
remedy. "Smaller" is the other direction: the grid's own last column is black, and the stitch would be a third
black.

**What the frame check cannot see.** It compares tile grids, so its granularity is one tile: 512 px at the
fetched zoom. A frame inside the pano's own grid passes, and the stitch is cropped to it. So `fetch_equirect`
refuses, at zero requests, a frame that is not exactly 2:1 (`width == 2 * height`, as every GSV frame is): a
2048x800 frame of a 2048x1024 pano would otherwise come back as its top 800 rows, flagged nothing. **A 2:1 frame
less than one tile smaller than the pano's true frame still passes and comes back as the pano's top-left corner**
at that size, with nothing to show it: 16000x8000 of a 16384x8192 pano drops its right 384 columns and bottom 192
rows. Only photometa's level sizes can catch that (`choose_zoom`), and the package does not ask photometa. The
pre-2022 13312x6656 record of a 16384 pano is six tile columns off and is refused; this case needs a frame off by
less than one tile. The other way
round, a frame 2, 4 or 8 times the pano's size has the pano's grid at a lower level, so it is fetched, and
upscaled to the frame and flagged `upscaled`, unless `max_width` brings it back to or under the fetched width
(then neither). With no `max_width` that upscale allocates the whole frame after the fan-out: a 2 GiB
returned image at the 2**15 width cap, which is a frame twice a 16384x8192 pano (Pillow stores RGB at four
bytes a pixel). That is a floor, not the peak: while the resize runs, the fetched canvas, its crop and Pillow's
intermediate are alive too, so the transient peak is about 4 GiB. A `numpy.asarray` of the result keeps a
1.5 GiB array, but the conversion peaks about 3.5 GiB above the image while it runs, about 5.5 GiB in all.
Those are process commit charge on one Windows machine (Pillow 12.3.0; numpy 2.5.0 and the pinned 2.2.6 read the
same), read in the #246 review and its fix round, not Linux RSS. Size a worker for that, or pass `max_width` for
such a frame, or a corrected one.

**Async callers.** Never call the sync name in a handler. `fetch_equirect_async` runs the probe, the frame
check and the stitch in a worker thread (`asyncio.to_thread`) and the tile fan-out on your loop, so N concurrent
calls keep N x `CONCURRENCY` tiles in flight and use N worker threads of the loop's default executor; there is no
limiter across calls. That executor (`min(32, CPUs + 4)` threads) is shared with the rest of your application:
asyncio uses it for DNS lookups (aiohttp's default resolver) and every other `to_thread`. A probe or frame-check
thread is held for as long as cbk takes, up to 30 s per request, and a 429 or 5xx is retried up to five times
with backoff, so on a slow or refusing cbk one call can hold a thread for minutes, and your own lookups queue
behind it. Cap concurrent calls (an `asyncio.Semaphore`) well below the executor's size. Cancelling the
awaiting task cancels the tile tasks and closes the aiohttp session; a probe, frame check or stitch already
running in its thread finishes in the background. In the sync call, `asyncio.run` waits for that thread on the
way out, so a Ctrl-C during the probe arrives when its request returns.

**The pieces.** `fetch_equirect` runs these three, in this order; compose them yourself when you have photometa
or want the scraper's control:

```python
zoom = gsv_tiles.probe_zoom(pano_id)                  # 5, 3, or None
if zoom is None:
    ...                                               # no imagery at either zoom: the pano is gone
elif not gsv_tiles.frame_covers_pano(pano_id, width, height, zoom):
    ...                                               # Google serves it LARGER than (width, height): refuse
else:
    stitched = gsv_tiles.fetch_pano_image(pano_id, width, height, zoom)
    image = stitched.image                            # a PIL image at exactly (width, height)
```

1. **`probe_zoom(pano_id)`** asks for tile (0, 0) at zoom 3 and zoom 5 (two requests). `None` means both came
   back exactly black on a 200, which is how cbk answers a retired pano: the pano is gone. Any status but 200
   raises `requests.HTTPError` instead, so a 403 with a black body is never read as "gone".
2. **`frame_covers_pano(pano_id, width, height, zoom)`** asks three tiles at the edges of the grid that
   `(width, height)` implies. `False` means a tile past the grid has imagery: Google serves the pano larger, and
   fetching would return its top-left corner at your exact dimensions, with nothing to show it. It raises
   `FrameDisagreementError` when the grid's own last column is black: Google serves it smaller, and the stitch
   would be a third black. **Ask it only after the probe found imagery**: cbk answers a retired pano with black
   tiles everywhere, which this check reads as "smaller".
3. **`fetch_pano_image(pano_id, width, height, zoom)`** fans out every tile of the grid (`CONCURRENCY` in
   flight), stitches them, and returns `StitchedPano(image, undersized_tiles, upscaled)`. `upscaled` is true when
   only a lower zoom covered the frame and the image was LANCZOS-upscaled to `(width, height)`; it holds less
   imagery than its size says. A failed tile, or a stitch more than half exactly black, raises: transient, try
   another day. It calls `asyncio.run`, so it is for synchronous code only.

**Push-back.** A tile that answers 429 or 403, or lands on Google's interstitial at any status, raises
`TilePushbackError`, which the tile retry policy never retries, and the pano's remaining tiles are abandoned at
the first one. `pushback_reason(exc)` reads every shape of refusal (`'HTTP 429'`, `'HTTP 403'`,
`'interstitial'`) and returns `None` for anything that is merely weather: a timeout, a reset, a 5xx storm. A
non-`None` answer means Google is refusing this host. Stop for the night. Retrying a refusal is how a soft rate
limit is turned into a block, and before the scraper learned that, one refused 16384-wide pano cost 5,120
requests.

**What it does not do.** It never writes a file, keeps no ledger, has no breaker and no block latch, and makes
no display copy: those are the nightly scraper's policy, in `downloaders/gsv.py`, which composes these same
functions with them. It fetches no photospheres: a `CAoS` id is refused by name (`PhotosphereUnsupportedError`,
#223; `is_photosphere_id` is the test), where the scraper fetches one from the photo host. **Never write what
you fetch over a stored pano.** The store is an archive, not a cache
(`docs/ops.md`): about half of the labelled panos are already retired at Google and about a quarter of the rest
come back re-rendered, so the stored file is usually the only copy of that picture.

**One URL builder.** `tile_url(pano_id, zoom, x, y)` builds every tile request from `CBK_BASE_URL`, so a
parameter added there reaches the fan-out, the probe and the frame check at once. Do not add viewer parameters
without measuring them: `fover`, copied from the Street View viewer, halved the polar rows of zoom 5 (#73).

**Settings.** `HEADERS` (one picked at random per request), `PROXIES` and `CONCURRENCY` (8) are read at call
time. Change them with `configure(headers=..., proxies=..., concurrency=...)`; the scraper configures them from
its `config.py` at import, whose `headers_list` the package default `DEFAULT_HEADERS` copies (a test holds the
two equal). Logging goes to the root logger, with the scraper's `IMAGEDOWNLOAD:` prefix. `sidewalk_panorama_tools`
itself never imports this module, so the base install stays free of the network stack.

## Monocular depth and the crop — `sidewalk_panorama_tools.mono_depth`

The depth model and the crop rule that training (sidewalk-validator-ai) and serving (sidewalk-ai-api) must share,
defined once (#222 step 3). Both consumers, and a third copy in RampNet, carry their own: a model trained on one
crop and served another loses accuracy without an error anywhere. **This is not Google's depth map**
([docs/depth.md](depth.md), the scraper's `.depth.npz`), and not CropRunner's `v3-depth` sizing rule
([docs/cropper.md](cropper.md)). It is a monocular estimate, Depth Anything V2's metric model, run on the label view.

**The rule.** The view is the one the consumers render: `label_view(x_norm, y_norm, fov_h_deg=90.0, size=2048)` of
an 8192 x 4096 pano (`VIEW_FOV_DEG`, `VIEW_SIZE_PX`). The statistic is the depth at its **centre pixel**,
`depth[h // 2, w // 2]` (`centre_depth_m`), one pixel, not a window or a median. The crop's half-width is
`int(6100 / depth_m)` (`crop_half_px`, `CROP_DEPTH_CONSTANT = 6100`), truncated, computed in float64 even from a
float32 depth (the reciprocal form `int((1 / d) * 6100)` and an undeclared float32 division each land one pixel
higher on some depths; the tests carry one of each). The square is cut around the view centre and clipped to the
frame (`crop_box`; `clipped` is True when it reached past an edge: half-width 1024 on a 2048 view is the whole view,
1025 is clipped), then resized to a 640 px long side with `cv2.INTER_CUBIC` (`resized_dims`, `CROP_LONG_SIDE_PX`).
sidewalk-validator-ai#21 owns the constant and the statistic: its sweep kept 6100 (2026-11-29).

```python
from sidewalk_panorama_tools.geometry import label_view, render_view
from sidewalk_panorama_tools.mono_depth import (DepthEstimator, VIEW_FOV_DEG, VIEW_SIZE_PX, depth_sized_crop)

estimator = DepthEstimator()                                   # vitb, the pinned checkpoint, cuda/mps/cpu
view, tilt = label_view(x_norm, y_norm, fov_h_deg=VIEW_FOV_DEG, size=VIEW_SIZE_PX, camera_pitch=pitch)
view_rgb = render_view(pano_rgb, view, tilt)                   # pano_rgb: 8192 x 4096, RGB
depth_m = estimator.depth_at_centre(view_rgb, color_order='RGB')
crop, crop_half, clipped = depth_sized_crop(view_rgb, depth_m) # 640 px long side, RGB stays RGB
```

The rule alone (`centre_depth_m`, `crop_half_px`, `crop_box`, `resized_dims`) is numpy only. `crop_half_px` raises
`ValueError` for a depth that is not a finite, positive number (`bool` included) and for a quotient that overflows;
`crop_box` refuses a half-width below 1. `centre_crop(view, crop_half)` and `depth_sized_crop(view, depth_m)` cut and
resize; they take no channel order, because the resize works per channel and keeps whatever order the image has.

**`color_order` is required.** `DepthEstimator.infer(image, color_order=...)` and `depth_at_centre` take `'RGB'` or
`'BGR'` and have no default. An array carries no channel order; every image this package renders is RGB; upstream's
entry point takes BGR; and the two consumers differ (the validator renders RGB, the API BGR). A missed flip moves the
centre depth by a median 0.26 m with no error (the validator's `docs/serving-parity-2026-10.md`). With no default,
neither consumer inherits the other's convention.

**The model.** Depth Anything V2 metric, trained on Virtual KITTI to 80 m (`DATASET`, `MAX_DEPTH_M`), input size 518
(`INPUT_SIZE`), encoder `vitb` by default (`DEFAULT_ENCODER`, the one place the default is written); `vits` and `vitl`
stay selectable for the validator's ablations. `infer` returns an (H, W) float32 array in metres. It does not call
upstream's `infer_image`, which sends its input to cuda, else mps, whatever device the model is on (so a caller could
not keep it off GPU 0, and the API crashed on Apple silicon); it builds the same preprocessing from upstream's own
transforms, sends the tensor to the model's device and nowhere else, and upsamples as upstream does. It equals
`infer_image` bit for bit: on the CPU, on the real architecture in CI; on the real checkpoint, over 16 label views on a CPU and on a CUDA GPU
([the report](../reports/2026-12-08-mono-depth-wrapper-parity.md)). `device=None` is cuda, else mps, else cpu,
upstream's order; an explicit device is honoured. `provenance` is a dict a run record can store: the encoder, the
checkpoint's revision and sha256, the upstream commit, the package, torch, torchvision and OpenCV versions, the device,
and whether xformers is active.

**The checkpoints are pinned, and nothing else loads.** `CHECKPOINTS` holds the three vkitti files by Hugging Face
repo, file, revision (a commit, never a branch), sha256 and size:

| Encoder | Repo (`depth-anything/...`) | Revision | sha256 | Bytes |
|---|---|---|---|---|
| `vits` | `Depth-Anything-V2-Metric-VKITTI-Small` | `c725b8589bdf6ab04072cab74c0467830db80d6d` | `9203e538...` | 99,221,808 |
| `vitb` | `Depth-Anything-V2-Metric-VKITTI-Base` | `e96fd0c8cedf1825a55b9c61309f754982948df0` | `4dad67a7...` | 389,964,656 |
| `vitl` | `Depth-Anything-V2-Metric-VKITTI-Large` | `070e97e4b80e317ec1d03c19927304f4091a180b` | `239b1054...` | 1,341,401,064 |

`DepthEstimator()` with no `checkpoint` calls `fetch_checkpoint(encoder)`, which downloads the pinned file through
`huggingface_hub.hf_hub_download` on first use, into the standard Hugging Face cache (`HF_HOME` / `HF_HUB_CACHE`, or
`cache_dir=`), and then reads it from there; `HF_HUB_OFFLINE=1` works once it is cached, so a Docker image can call
`fetch_checkpoint()` at build time and run offline. `DepthEstimator(checkpoint=path)` takes a pre-staged copy, on a
cluster's storage for example, and makes no Hub call; on a shared cluster filesystem that is also the way round the Hub
library's file locking. Either way the file's size and sha256 must equal its encoder's pin, checked before
`torch.load(..., weights_only=True)` reads it, every time (the Hub library does not re-hash a cached file); otherwise
`CheckpointMismatchError` (a `ValueError`). There is no argument that loads another file: the maximum depth is not
stored in a checkpoint, so one trained to another maximum has the same shapes, loads cleanly and returns depths scaled
by the ratio. Supporting another checkpoint is a release that pins it with its maximum depth.

**What to install.** The rule needs only the base install. The pixel crop needs OpenCV, and `DepthEstimator` needs the
`[depth]` extra (torch, torchvision, huggingface_hub) **plus** OpenCV:

```bash
pip install "sidewalk-panorama-tools[depth] @ git+https://github.com/ProjectSidewalk/sidewalk-panorama-tools@<tag>"
pip install opencv-python          # or opencv-python-headless: either one, never both in one environment
```

OpenCV is deliberately not in the extra: both consumers already pin `opencv-python`, and an extra naming either build
would put two in one environment. Each import is lazy, so the module imports on the base install, and a missing one
raises an `ImportError` that says what to install. `sidewalk_panorama_tools` itself never imports this module.

**xformers.** Upstream's attention layers switch to xformers whenever it is importable, and log
`xFormers not available` to stderr when it is not. Neither consumer installs it, and the parity results above are
without it; `provenance['xformers']` records which path ran.

**Where the model code comes from.** Upstream's `metric_depth/depth_anything_v2` subtree at commit
`a561b849ebae10a6f5ef49e26c83cbbcd36c71bf` (`UPSTREAM_COMMIT`), 12 files, is carried verbatim in
`sidewalk_panorama_tools/_vendor/depth_anything_v2/`, with upstream's notice file beside it; the package metadata
covers the vendored files. Nothing in it is edited or added. `tests/fixtures/mono_depth/vendor_manifest.json` pins
every file's bytes (built from upstream by the script beside it), and the CI wheel step checks the installed copy
against it. So `pip install` is enough: no submodule, no `sys.path` edit. Upstream is not installable with pip, and
Hugging Face's `transformers` port preprocesses differently, so its depths would not match the ones today's training
crops were sized with.

**Known limits.**

* `cv2.INTER_CUBIC` runs twice, in the model's preprocessing and in the crop, so the OpenCV version and the CPU
  architecture both move results. It differs by one grey level on a few percent of pixels between arm64 and x86_64
  builds (the validator's parity report). Training and serving both run x86_64 with OpenCV 4.12.0.88, which CI pins.
* Results are bit-identical only on one device and one software stack. Across torch releases the validator measured
  1.8 mm of centre-depth movement; an NVIDIA A40 moved the 16 measured views by up to 1.86 mm (the 14 golden ones by 1.74 mm; TF32 at PyTorch's defaults) and
  another x86_64 CPU by up to 0.019 mm, with no half-width changed (the report's "On a GPU"). On the GPU, too, `infer`
  equals upstream's `infer_image` bit for bit, and repeats exactly. The committed golden values carry a 5 mm tolerance,
  and the half-width is asserted only on views whose depth is at least that far from a truncation boundary (the bins are
  d²/6100 wide: 1.6 cm at 10 m).

## Tilt from the image — `sidewalk_panorama_tools.image_tilt`

Where a pano's rig pose is missing or wrong (Mapillary's placeholder poses, a fallen rig, a photosphere), the
image itself still shows which way is up. `image_tilt` measures it with GeoCalib (Veicht et al., ECCV 2024) and
returns world up in the pano's own frame (#270). It is the estimator of sidewalk-auto-labeler's tilt study
(`scripts/image_tilt_study.py` at `e959f9a8d71f84ddbe84d58749e171a8624a395f`, its PR 226), GeoCalib path only, ported
here so the store sweep and other consumers share one copy. It decides nothing: there is no threshold, because
whether 8 or 10 degrees counts as "tilted" waits for a larger tilted sample.

```python
import numpy as np
from PIL import Image
from sidewalk_panorama_tools.image_tilt import TiltEstimator

estimator = TiltEstimator()                       # the pinned weights; cuda when available, else cpu
pano = np.asarray(Image.open("pano.jpg").convert("RGB"))   # any width; the stored frame (rig frame)
est = estimator.estimate(pano)
est.up_rfu, est.tilt_deg, est.direction_deg, est.sigma_deg, est.views_used
```

**What it does.** Four square views, 512 px and 90 degrees, at headings 0, 90, 180 and 270, rendered by
`geometry.render_view` from the pano box-reduced once by `geometry.View(0, 0, 90, 512, 512).reduction_factor(W)`
(k = 1, 3, 5, 8, 10 at widths 2048, 5760, 8192, 13312, 16384). GeoCalib gives each view's up and its roll and pitch
uncertainty, with the focal length fixed to the views' 256 px. (`box_reduce` rounds the reduced pano to uint8 and the
view rounds again, where `render_view`'s own k > 1 path rounds once; at most about a grey level.) The four are combined by an inverse-variance mean that
starts at the medoid view, drops views more than 3 sigma off (sigma floored at 2 degrees for that test), and inflates
the sigma by the reduced chi-square when the views disagree (`combine_ups`). GeoCalib, like most upright models, reads
a scene turned 90 or 180 degrees as nearly upright, so pass 1 measures the pano in nine candidate frames (level, 45
degrees toward four headings, 90 degrees toward four more) and keeps the one with the lowest mean per-view sigma;
pass 2 measures again in the frame pass 1 levelled, so a large tilt is read as a small residual. Ten model calls per
pano. Each frame is the minimal rotation taking level to its up, never one built from pitch and roll: that one is
twisted 45 degrees at the 90 degree candidates, and the model sees different views.

**The result**, a `TiltEstimate`:

* `up_rfu`, world up as a unit vector in `pano_pose`'s RFU frame (right, forward, up; level is (0, 0, 1)). This is the
  estimate; everything else is derived from it or describes it.
* `tilt_deg` (90 minus up's elevation) and `direction_deg` (its bearing, in (-180, 180]): the rig-horizontal direction
  at that bearing sits `tilt_deg` above the gravity horizon. The direction means nothing for a tilt near 0.
* `pitch_deg` and `roll_deg`, `pano_pose`'s sign (`pano_pose.pose_from_up`; `pano_pose.up_from_pose` is the inverse).
  **Ill-conditioned near 90 degrees of pitch**: roll's error grows as 1/cos(pitch), 6.4 times at 81 degrees, the
  fallen-rig case. Prefer `up_rfu`.
* `sigma_deg` and `views_used` (pass 2's), `search_frame` (the winning pass-1 candidate), `frame_scores` (each
  candidate's mean per-view sigma; None for one that failed), the pass-1 result (`pass1_up_rfu`, `pass1_sigma_deg`,
  `pass1_views_used`), `reduction_factor`, `failures` (counts of each failure path below) and `model` (the GeoCalib
  commit, weights sha256, estimator revision, package and torch versions, device).

**When the model fails.** A view whose sigma is exactly 0 (GeoCalib returns 0 when its eigenvalue step fails; the study
then gave that view the most weight) or not finite counts as 90 degrees; a view whose up is not finite (or zero) is left
out of the combination, though its sigma still counts in the frame's score; a frame whose call raises, that has no
usable view, or whose views cancel (opposite ups, no mean) is dropped. With exactly two views left their medoid is
always a tie, and the start is the one with the lower sigma; three or four views are combined exactly as the study
did. No surviving frame raises `TiltEstimationError` with pass 1's first raised error (or, if no call raised, the
first empty frame) chained to it and named in the message, so a systematic fault (a tensor on the wrong device, out of
memory) is not read as "no estimate"; a failure in pass 2 raises it chained to pass 2's own error. The kept error's
frames are cleared, so a failed call's tensors are freed at once, not held through the remaining frames, and neither
exit keeps the caller's pano alive once the error is dropped. These are departures from the study, which had no such
handling; none fired on the parity inputs.

**Your own model.** `estimate_tilt(pano, calibrate)` is the numpy core, with the model as one function:
`calibrate(views)` takes a (4, 512, 512, 3) uint8 RGB batch and returns up in GeoCalib's camera frame (right, down,
forward; level up is (0, -1, 0)), (4, 3), and the roll and pitch uncertainties in radians, (4,) each.
`camera_up_to_rfu` is the one place that frame is converted.

**What to install.** The numpy core needs only the base install. `TiltEstimator` needs three more things:

```bash
pip install "sidewalk-panorama-tools[tilt] @ git+https://github.com/ProjectSidewalk/sidewalk-panorama-tools@<tag>"
pip install --no-deps "geocalib @ git+https://github.com/cvg/GeoCalib@1dedb29f94fc11b896c5f572005978aeebccd67f"
pip install opencv-python          # or opencv-python-headless: either one, never both in one environment
```

`[tilt]` is what GeoCalib's inference path imports: `torch>=2.6`, `torchvision` and `kornia`. GeoCalib goes in at the
pinned commit with `--no-deps`, so its declared `opencv-python` cannot land beside a headless build and its
`matplotlib` (used only by its plotting files) is not installed. `TiltEstimator` reads pip's install record and refuses
a GeoCalib recorded at another commit (`GeoCalibVersionError`); one with no record, a copy on `sys.path` say, is
accepted and reported as `unknown` in `model`. torch older than 2.6 is refused: GeoCalib's loader calls `torch.load`
with no `weights_only`, and 2.6 is where that defaults to the safe loader. Each import is lazy and a missing one raises
an `ImportError` naming all three lines; `sidewalk_panorama_tools` itself never imports this module.

**The weights.** `TiltEstimator()` calls `fetch_checkpoint()`, which downloads upstream's v1.0 release file
(`geocalib-pinhole.tar`, 116,074,121 bytes, sha256 `86d6aeacd8bbd974c59ce39f61854e00d36911c732ad89be471476fd708722ac`)
into `<torch.hub.get_dir()>/geocalib/pinhole.tar`, the file GeoCalib's own loader writes, so a machine that has run
GeoCalib before reuses its copy. `cache_dir=` moves it. `TiltEstimator(checkpoint=path)` takes a pre-staged copy (a
cluster compute node may have no network) and makes no network call. Either way the size and sha256 are checked before
GeoCalib loads the file, every time, and no argument skips it; GeoCalib is never asked for its own `"pinhole"`
download, which nothing verifies. A download is written under a temporary name beside the cache file and renamed into
place only once it verifies, so a bad or interrupted download leaves nothing behind. If two processes download at once
and the second rename fails (Windows will not replace a file another process has open), the file already in place is
checked and used. A file that is not the pin raises
`CheckpointMismatchError` (a `ValueError`); a bad file already in the cache is reported with its path and the remedy
(delete it, call again), never deleted.

**What it costs.** On an RTX 3070 about 9 to 10 s per pano at 2048 wide and 11 s at 13312 wide (the reduction and the
40 renders are numpy, on the CPU); on the CPU alone about 45 s at 2048
([the report](../reports/2026-12-12-image-tilt-port-parity.md#cost)).

**What is and is not validated.** The port reproduces the study: the study's own GeoCalib outputs, replayed call by
call, give its estimates to 1e-9 (test 5, in CI); and with the real model, on the sample pano and four rotations of it
(10, 45, 81 and 90 degrees), the port picks the study's frame every time and lands 0.007 to 0.045 degrees from its estimate over two GPU runs (the tolerance, twice the study's own spread, is 0.102). A near-level pano is a near tie in the frame search, so its estimate repeats to about 0.15 degrees, not 0.04 (13 runs at native width, [the report](../reports/2026-12-12-image-tilt-port-parity.md#the-native-width-and-past-90-degrees-recorded-not-asserted))
([the report](../reports/2026-12-12-image-tilt-port-parity.md)). On the study's 100 rated cards (nine
cities, one run at 2048 wide) the port is a median 0.029 and at most 0.516 degrees from the study's stored tilts. At the
study's fixed threshold, tilted above 7.73 degrees, it flags 5 of the 5 cards rated tilted and leaves 89 of the 92 rated
fine, against the study's 90: one card, whose stored tilt is that threshold. The study's own code, run once more
on the same cards, flips that same card and is no closer to its stored tilts than the port is, so J5 was judged a pass
([the report](../reports/2026-12-12-image-tilt-port-parity.md#j5-the-100-card-re-score-added-2026-12-13)).
All of this is agreement with the study, which is itself the accuracy evidence: its synthetic set was one rig's
panoramas (Laurens), and its 100 cards carry one rater's fine / tilted verdicts, not measured angles. Not validated:
the angle error on other rigs' imagery; any threshold on new panoramas (7.73 was chosen on those same cards); and tilts
past 90 degrees (on the one scene tried, an upside-down pano came back as the antipode of its true up, with an ordinary
sigma; [the report](../reports/2026-12-12-image-tilt-port-parity.md#the-native-width-and-past-90-degrees-recorded-not-asserted)).
The study's line-lean estimator is not ported.

## Provenance and releases

The view geometry is ported from RampNet `rampnet/crops.py` at commit
`4156847d12d3f4ccac6102f7770cd315d02791d0` and rebased onto `pano_pose`'s frame. The port drops RampNet's
four-way tilt-convention table (the sign is measured, so there is nothing to choose), its viewport view, its
equirect window, and its JPEG and hash helpers. `pano_pose.py` stays at the repo root because it is also
uploaded to makelab2 by itself; `sidewalk_panorama_tools.pose` re-exports it.

A geometry change is a release. Bump `version` in `pyproject.toml` and `__version__` together (a test checks
that they match), tag it, and say in the release what a consumer will see change when it re-pins.

**Releases.**

* **1.7.0** (#273, part of #222): adds `view_cutter` (`load_pano`, `frame_pano`, `cut_view`, `missing_pixels`), which
  cuts a view from a store file and pads the one known truncation; `geometry.view_px_to_pano_px` and
  `pano_px_to_view_px`; `View.roll_deg`, last and 0 by default; and `store.UnusablePano`, the new base of
  `PanoDimsMismatch`, which is still a `ValueError`. The base dependencies are unchanged. What a re-pinning consumer
  sees change: a `PanoDimsMismatch` raised in a process pool's worker now reaches the parent; before, it broke the
  pool. Nothing else. A view with no roll is the same byte for byte, in numpy and in torch.
* **1.6.1**: fixes in `review_sheet`. A key pressed straight after the zoom view closes acts on the card the view
  ended on; before, it changed the card that had opened the view, already rated, without a word (sidewalk-auto-labeler
  fixed its own copy in its PR 267). An Enter held on the zoom view's Close button no longer reopens the view, or,
  after the last card, exports once per repeat. A photo's number, on a card with several photos, is above the photo
  instead of over its corner, and a card with one photo has none, there or in the zoom view. What a re-pinning
  consumer sees change: rebuild a page to get the fixes; its storage keys and export are the same, so saved ratings
  carry on, and only the export's `builder` hash and version differ. Cards with several photos are one short line
  taller per photo row. No other module changed.
* **1.6.0** (#270): adds `image_tilt`, a pano's world up measured from the image with GeoCalib, the GeoCalib path of
  sidewalk-auto-labeler's tilt study ported (`TiltEstimator`, `TiltEstimate`, `estimate_tilt` with any model behind
  one function, `fetch_checkpoint`, `combine_ups`, the frame helpers), the `[tilt]` extra (`torch>=2.6`,
  torchvision, kornia; GeoCalib at a pinned commit and OpenCV are installed separately), and
  `pano_pose.up_from_pose` / `pose_from_up` (also in `pose`). The base dependencies are unchanged, and nothing in
  `geometry`, `torch_geometry`, `store`, `ps_math`, `labels`, `gsv_tiles`, `mono_depth` or `review_sheet` changed, so
  a consumer re-pinning sees the same views byte for byte. The module decides nothing: no threshold ships.
* **1.5.0** (#276): adds `review_sheet`, the rating-page builder (`build_card_sheet`, `pano_script`, `items_sha`,
  `bind_sha`, `newest_export`), moved from sidewalk-auto-labeler's `scripts/review_sheet.py` at `43debb8` with its
  page template and scripts as package data in `_review_sheet/`; standard library only, and never imported by
  `__init__`. Outside its own script, a page built with it equals the page the source module built from the same
  inputs, byte for byte. New since the move: per-card timing in its own storage key, and a version-2 export that
  adds `timing`, `export_version`, the `rubric`'s wording and hash, `bind_sha256_16`, `n_items` and `builder`
  (with `verify_export` and `code_sha256_16`; the first seven keys are unchanged); a Back to last rated button and
  key, no maximum on the number of answers (keys still stop at nine), and a visible cue during the input lockout.
  The template gained only that button and the cue's CSS rule.
  What a consumer replacing its copy sees change: the import is `sidewalk_panorama_tools.review_sheet`, and the
  `vendor` command and `main()` are gone. The base dependencies are unchanged, and nothing in `geometry`, `pose`,
  `torch_geometry`, `store`, `ps_math`, `labels`, `gsv_tiles` or `mono_depth` changed.
* **1.4.0** (#222 step 3): adds `mono_depth`, the Depth Anything V2 metric wrapper (`DepthEstimator`,
  `fetch_checkpoint`, the three pinned vkitti checkpoints, `vitb` by default) and the `6100 / depth` crop rule
  (`centre_depth_m`, `crop_half_px`, `crop_box`, `resized_dims`, and with OpenCV `centre_crop` and
  `depth_sized_crop`); a vendored subpackage, `sidewalk_panorama_tools._vendor.depth_anything_v2` (upstream's model
  code at `a561b849ebae10a6f5ef49e26c83cbbcd36c71bf`, verbatim, with upstream's notice file; the package metadata now
  covers it); and the `[depth]` extra (torch, torchvision, huggingface_hub; OpenCV is yours to install). The base
  dependencies are unchanged, and nothing in `geometry`, `pose`, `torch_geometry`, `store`, `ps_math`, `labels` or
  `gsv_tiles` changed, so a consumer re-pinning sees the same views byte for byte. Both consumers pin 1.0.0 today;
  on the way to 1.4.0 they also cross 1.1.0, which made `pillow` a base dependency, and the additions in 1.1.0 to
  1.3.0 above. What each consumer replaces is listed in [the report](../reports/2026-12-08-mono-depth-wrapper-parity.md#what-each-consumer-replaces);
  the two must re-pin together.
* **1.3.0** (2026-11-15, #236): adds `gsv_tiles.fetch_equirect`, the one-call fetch (probe, frame check, tile
  fan-out, optional `max_width`), and its awaitable form `fetch_equirect_async`; three refusals a consumer can
  catch by name (`PanoGoneError`, `ZoomDisagreementError`, `PhotosphereUnsupportedError`, each a `ValueError`);
  and `is_photosphere_id` (moved from `downloaders/gsv.py`, which re-exports it). A consumer replacing a copied
  fetcher should expect `FrameDisagreementError` where its copy returned a silently cropped pano (the frame check;
  see the section above), and a `ValueError` at zero requests for a frame that is not exactly 2:1 or is wider
  than 2**15. It is not complete protection: a 2:1 frame less than one tile smaller than the pano's true frame
  still comes back as its top-left corner, which only photometa can tell. The three new errors pickle intact.
  Otherwise additions only: `fetch_pano_image`, `probe_zoom` and `frame_covers_pano` behave as in 1.2.0, the
  `[gsv]` extra and the base dependencies are unchanged, and nothing in `geometry`, `pose`, `torch_geometry`,
  `ps_math`, `labels` or `store` changed, so a consumer re-pinning sees the same views byte for byte.
* **1.2.0** (2026-11-06, #222 step 2): adds `gsv_tiles`, the GSV tile fetcher the nightly scraper runs
  (moved from `downloaders/gsv.py`, which re-exports it), behind the new `[gsv]` extra (`requests`, `urllib3`,
  `aiohttp`, `backoff`), and `store.black_fraction` (moved from `downloaders/common.py`, which re-exports it).
  The base install's dependencies are unchanged, and nothing in `geometry`, `pose`, `torch_geometry`,
  `ps_math` or `labels` changed, so a consumer re-pinning sees the same views byte for byte.
* **1.1.0** (2026-11-05, #222 steps 4-6): adds `store` (the pano store's layout, moved here from
  `downloaders/common.py`, which re-exports it), `ps_math` (the front end's click math, moved here from
  `reports/scripts/pov_replay.py`, with the new inverse `pov_from_pano_xy`), `labels` (vote arithmetic with explicit policies), and `pillow` as a
  dependency. Its refusals (#231): `store.shard` and the path builders raise `ValueError` for a pano id that
  is not a `str` of at least two characters; `read_pano` raises the file system's own `OSError`;
  `labels.label_uid` refuses a non-finite id and a non-`str` city; `is_validated` refuses a fraction that is
  not a number (`str`, `bool` and `numpy.bool_` included) with `ValueError`.
  Nothing in `geometry`, `pose`
  or `torch_geometry` changed, so a consumer re-pinning sees the same views byte for byte.
* **1.0.0**: the gnomonic label view, `pose`, and the torch twin.
