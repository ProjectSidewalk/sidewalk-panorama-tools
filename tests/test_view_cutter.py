"""Tests for sidewalk_panorama_tools.view_cutter and the point mapping and roll it uses in geometry (#273).

numpy and Pillow only, network-free, synthetic panoramas. The consumer repos' own cutters are transcribed here
(source named on each) and compared with the shared one, so a convention change shows up as a disagreement.
"""

import dataclasses
import io
import math
import multiprocessing
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pytest
from PIL import Image

from sidewalk_panorama_tools import geometry as g
from sidewalk_panorama_tools import store
from sidewalk_panorama_tools import view_cutter as vc

W, H = 2048, 1024
COVERED = (1664, 832)       # 13/16 of each axis: the 13312x6656 truncation at an eighth of the size


def smooth_pano(width=W, height=H):
    """A pattern that is smooth on the sphere: continuous across the seam, constant along the pole rows."""
    lon = (np.arange(width) + 0.5) / width * 2 * np.pi
    colat = ((np.arange(height) + 0.5) / height * np.pi)[:, None]
    return np.stack([127 + 100 * np.sin(colat) ** 3 * np.sin(3 * lon),
                     np.broadcast_to(127 + 100 * np.cos(4 * colat), (height, width)),
                     127 + 100 * np.sin(colat) ** 6 * np.cos(5 * lon + 1)], axis=-1).round().astype(np.uint8)


PANO = smooth_pano()


@pytest.fixture
def small_truncation(monkeypatch):
    """The known truncation, at an eighth of the size."""
    monkeypatch.setitem(vc.TRUNCATED_FRAMES, COVERED, (W, H))
    return PANO[:COVERED[1], :COVERED[0]]


# yaw, pitch, roll, width, height, fov: level, both sides of the seam, steep, straight down, over the zenith
VIEWS = [g.View(0, 0, 90, 640, 640), g.View(180, -30, 90, 640, 640), g.View(-179.9, -20, 60, 640, 360, 12),
         g.View(75, -80, 90, 640, 640, -35), g.View(10, -90, 90, 400, 640), g.View(200, 88, 100, 640, 400, 170),
         g.View(-60, -35, 120, 1440, 960, 5)]
TILTS = [None, (3.0, None), (-4.0, 6.0)]


# ----------------------------------------------------------------------------- the mapping, both ways

@pytest.mark.parametrize('tilt', TILTS)
@pytest.mark.parametrize('view', VIEWS)
def test_view_to_pano_to_view_round_trip(view, tilt):
    tilt = tilt and g.tilt_matrix(*tilt)
    x, y = np.meshgrid(np.linspace(0, view.width, 41), np.linspace(0, view.height, 37))
    px, py = g.view_px_to_pano_px(x, y, view, 16384, 8192, tilt)
    assert px.min() >= 0 and px.max() < 16384 and py.min() >= 0 and py.max() <= 8192
    bx, by = g.pano_px_to_view_px(px, py, view, 16384, 8192, tilt)
    assert np.hypot(bx - x, by - y).max() < 1e-4


@pytest.mark.parametrize('tilt', TILTS)
def test_pano_to_view_to_pano_round_trip_across_the_seam(tilt):
    tilt = tilt and g.tilt_matrix(*tilt)
    view = g.View(180, -20, 90, 640, 480, 25)
    px, py = np.array([16383.9, 0.0, 0.1, 15800.0, 500.0]), np.array([4500.0, 5000.0, 5200.0, 4600.0, 5500.0])
    back_x, back_y = g.view_px_to_pano_px(*g.pano_px_to_view_px(px, py, view, 16384, 8192, tilt), view, 16384, 8192, tilt)
    assert np.abs((back_x - px + 8192) % 16384 - 8192).max() < 1e-6 and np.abs(back_y - py).max() < 1e-6


@pytest.mark.parametrize('view', VIEWS)
def test_the_point_mapping_is_the_renders_own_grid(view):
    tilt = g.tilt_matrix(3.0, -2.0)
    sx, sy = g.sampling_grid(view, tilt, W, H)
    x, y = np.meshgrid(np.arange(view.width) + 0.5, np.arange(view.height) + 0.5)
    px, py = g.view_px_to_pano_px(x, y, view, W, H, tilt)
    assert np.array_equal(px, sx) and np.array_equal(py, sy)


def test_scalars_in_scalars_out_and_the_docstring_example():
    x, y = g.view_px_to_pano_px(512, 512, g.View(0, -30, 90, 1024, 1024), 16384, 8192)
    assert type(x) is float and (x, y) == pytest.approx((8192.0, 8192 * (0.5 + 30 / 180)))
    assert all(math.isnan(v) for v in g.pano_px_to_view_px(0, 4096, g.View(0, 0, 90, 64, 64), 16384, 8192))


@pytest.mark.parametrize('view', [v for v in VIEWS if v.width == 640])
def test_a_blob_drawn_in_the_pano_is_where_the_inverse_says(view):
    """Pixels, not only formulas: a round spot on the sphere, cut, and its centroid mapped back."""
    pixel_rays = g.lonlat_to_ray(*g.pano_px_to_lonlat(np.arange(W) + 0.5, np.arange(H)[:, None] + 0.5, W, H))
    target = (view.width * 0.55, view.height * 0.42)
    pano_xy = g.view_px_to_pano_px(*target, view, W, H)
    ray = g.lonlat_to_ray(*g.pano_px_to_lonlat(*pano_xy, W, H))
    spot = np.exp((pixel_rays @ ray - 1) / (2 * math.radians(0.7) ** 2)).astype(np.float64)
    cut = vc.cut_view(vc.frame_pano(spot, W, H), view)
    y, x = np.mgrid[:view.height, :view.width] + 0.5
    centroid = [(cut.image * axis).sum() / cut.image.sum() for axis in (x, y)]
    assert np.hypot(centroid[0] - target[0], centroid[1] - target[1]) < 0.1


# ----------------------------------------------------------------------------- roll

@pytest.mark.parametrize('roll', [7.0, -20.0])
def test_roll_has_the_poses_sign(roll):
    """A level pano seen by a camera rolled r is what a rig rolled r has straight ahead: one sign, pano_pose's."""
    rolled = g.view_rays(g.View(0, 0, 80, 64, 48, roll)) @ g.tilt_matrix(0.0, roll, beta=1.0).T
    assert np.allclose(rolled, g.view_rays(g.View(0, 0, 80, 64, 48)), atol=1e-12)


def test_positive_roll_is_left_side_up_and_turns_the_scene_counter_clockwise():
    view = g.View(0, 0, 90, 200, 200, 30)
    right_of_centre = g.project_lonlat(20, 0, view)
    assert right_of_centre[0] > 100 and right_of_centre[1] < 100      # a level point on the right has gone up
    assert g.project_lonlat(0, 0, view) == pytest.approx((100, 100))  # the axis has not moved
    assert g.view_px_to_pano_px(0, 100, view, W, H)[1] < H / 2        # the left edge looks above the horizon


def test_a_level_view_is_unchanged_by_the_roll_field():
    assert g.View(10, -20, 90, 64, 48) == g.View(10, -20, 90, 64, 48, 0.0)
    fwd, right, up = g._basis(10, -20)
    assert right[2] == 0.0 and np.array_equal(up, np.cross(right, fwd))


# ----------------------------------------------------------------------------- whole panoramas

@pytest.mark.parametrize('tilt', TILTS)
def test_a_whole_pano_is_render_view_exactly(tilt):
    tilt = tilt and g.tilt_matrix(*tilt)
    pano = vc.frame_pano(PANO, W, H)
    assert not pano.truncated and pano.pixels is PANO
    for view in (VIEWS[2], g.View(180, -30, 90, 150, 100)):     # the second is reduced (k > 1)
        cut = vc.cut_view(pano, view, tilt)
        assert np.array_equal(cut.image, g.render_view(PANO, view, tilt))
        assert cut.image.shape == (view.height, view.width, 3) and cut.image.dtype == np.uint8
        assert cut.missing.shape == (view.height, view.width) and cut.missing_share == 0.0
        assert np.array_equal(vc.missing_pixels(pano, view, tilt), cut.missing)
        assert cut.view == view and cut.tilt is tilt


def test_bad_view_arguments_are_plain_value_errors():
    pano = vc.frame_pano(PANO, W, H)
    good = g.View(0, 0, 90, 64, 64)
    for view, limit in [(dataclasses.replace(good, fov_h_deg=180), 0.25), (dataclasses.replace(good, width=0), 0.25),
                        (dataclasses.replace(good, height=0), 0.25), (dataclasses.replace(good, yaw_deg=math.nan), 0.25),
                        (good, -0.1), (good, 25), (good, math.nan)]:
        with pytest.raises(ValueError) as caught:
            vc.cut_view(pano, view, max_missing=limit)
        assert not isinstance(caught.value, store.UnusablePano)


# ----------------------------------------------------------------------------- the truncated file

@pytest.mark.parametrize('size', [640, 200, 90])      # k = 1, 3 and 7: with and without anti-aliasing
@pytest.mark.parametrize('yaw', [0, 60, 100, -100, 180, -179.9])
def test_a_truncated_pano_gives_the_whole_panos_pixels_or_says_missing(small_truncation, yaw, size):
    view = g.View(yaw, -30, 90, size, size, 10)
    pano = vc.frame_pano(small_truncation, W, H)
    assert pano.truncated and (pano.width, pano.height) == (W, H) and pano.covered == COVERED
    cut = vc.cut_view(pano, view, max_missing=1)
    whole = g.render_view(PANO, view)
    assert 0 < cut.missing_share < 1
    assert np.array_equal(cut.image[~cut.missing], whole[~cut.missing])
    # and "missing" is not over-claimed: past one reduced pixel, every marked pixel looks at the lost part
    sx, sy = g.sampling_grid(view, None, W, H)
    k = view.reduction_factor(W)
    lost = (sx >= COVERED[0]) | (sy >= COVERED[1])
    near = (sx >= COVERED[0] - 2 * k) | (sx <= 2 * k) | (sy >= COVERED[1] - 2 * k)
    assert (cut.missing | ~lost).all() and (near | ~cut.missing).all()
    assert np.array_equal(cut.missing, vc.missing_pixels(pano, view))


def test_reading_the_truncated_file_as_a_whole_sphere_is_what_goes_wrong(small_truncation):
    """The defect of sidewalk-auto-labeler#238 and #239, and that padding removes it."""
    view = g.View(-40, -10, 60, 480, 480)
    whole = g.render_view(PANO, view)
    naive = g.render_view(small_truncation, view)
    cut = vc.cut_view(vc.frame_pano(small_truncation, W, H), view)
    assert np.abs(naive.astype(int) - whole).mean() > 20
    assert np.array_equal(cut.image, whole) and cut.missing_share == 0.0
    # the file's middle row is not the horizon: it is 0.40625 of the way down the real frame, 16.875 deg up
    assert g.pano_px_to_lonlat(0, COVERED[1] / 2, W, H)[1] == pytest.approx(16.875)


def test_the_missing_share_and_its_limit(small_truncation, monkeypatch):
    pano = vc.frame_pano(small_truncation, W, H)
    view = g.View(0, -30, 90, 640, 640)
    share = vc.cut_view(pano, view).missing_share
    assert share == pytest.approx(0.14, abs=0.005)      # sidewalk-auto-labeler's view_black_fraction(0.0)
    assert vc.cut_view(pano, view, max_missing=share).missing_share == share        # the limit itself is accepted
    with pytest.raises(vc.TooMuchMissing) as caught:
        vc.cut_view(pano, view, max_missing=share - 1e-6)
    assert caught.value.share == share and '14.' in str(caught.value)
    monkeypatch.setattr(g, 'sample_grid', lambda *a: pytest.fail('rendered a view it should refuse'))
    with pytest.raises(vc.TooMuchMissing):
        vc.cut_view(pano, g.View(146.25, -30, 90, 640, 640))


@pytest.mark.parametrize('size', [640, 200, 90, 150])       # k = 1, 3, 7 and 4: 3 and 7 do not divide the 1024 rows
@pytest.mark.parametrize('yaw,pitch', [(0, -30), (100, -45), (-60, -56)])
def test_the_mask_is_a_picture_of_the_covered_area(small_truncation, yaw, pitch, size):
    """Exactly, both ways: draw 1 where the file has imagery, render that, and what is not fully 1 is missing."""
    view = g.View(yaw, pitch, 90, size, size, 10)
    covered = np.zeros((H, W), np.float64)
    covered[:COVERED[1], :COVERED[0]] = 1
    expected = g.render_view(covered, view) < 1 - 1e-6
    assert expected.any() and not expected.all()
    assert np.array_equal(vc.missing_pixels(vc.frame_pano(small_truncation, W, H), view), expected)


def test_the_default_limit_is_a_quarter(small_truncation):
    pano = vc.frame_pano(small_truncation, W, H)
    shares = []
    for yaw in range(0, 147, 3):
        view = g.View(yaw, -30, 90, 160, 160)
        shares.append(vc.cut_view(pano, view, max_missing=1).missing_share)
        if shares[-1] > 0.25:
            with pytest.raises(vc.TooMuchMissing) as caught:
                vc.cut_view(pano, view)
            assert caught.value.limit == 0.25
        else:
            vc.cut_view(pano, view)
    assert any(0.2 < s <= 0.25 for s in shares) and any(0.25 < s < 0.3 for s in shares)     # close on both sides


def test_a_pano_with_tilt_masks_the_tilted_view(small_truncation):
    pano = vc.frame_pano(small_truncation, W, H)
    view, tilt = g.label_view(0.5, 0.75, 60, 300, camera_pitch=9)
    cut = vc.cut_view(pano, view, tilt, max_missing=1)
    assert np.array_equal(cut.image[~cut.missing], g.render_view(PANO, view, tilt)[~cut.missing])
    assert cut.missing_share != vc.cut_view(pano, view, max_missing=1).missing_share


def test_grey_and_float_panos_keep_their_dtype(small_truncation):
    for pixels in (small_truncation[..., 0], small_truncation[..., 0].astype(np.float32)):
        pano = vc.frame_pano(pixels, W, H)
        cut = vc.cut_view(pano, g.View(0, 0, 60, 64, 48))
        assert pano.pixels.dtype == cut.image.dtype == pixels.dtype and cut.image.shape == (48, 64)


# ----------------------------------------------------------------------------- files

def write_jpeg(path, pixels, **kwargs):
    Image.fromarray(pixels).save(path, quality=95, **kwargs)
    return str(path)


def test_the_real_truncated_size_from_a_file(tmp_path, monkeypatch):
    """13312x6656 of 16384x8192, on disk, through the unpatched table: grey, and flat enough to be quick."""
    monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', store.MAX_PANO_PIXELS)
    assert vc.TRUNCATED_FRAMES == {(13312, 6656): (16384, 8192)}
    whole = np.broadcast_to((np.arange(8192) // 64 + 60).astype(np.uint8)[:, None], (8192, 16384))
    path = write_jpeg(tmp_path / 'p.jpg', np.ascontiguousarray(whole[:6656, :13312]))
    pano = vc.load_pano(path, 16384, 8192)
    assert pano.pixels.shape == (8192, 16384, 3) and pano.covered == (13312, 6656)
    view = g.View(-30, -20, 60, 256, 256)
    cut = vc.cut_view(pano, view)
    assert cut.missing_share == 0.0
    assert np.abs(cut.image[..., 0].astype(int) - g.render_view(whole, view)).max() <= 2       # JPEG
    genuine = vc.load_pano(path, 13312, 6656)       # the same file, for a pano recorded at that size
    assert not genuine.truncated and genuine.width == 13312


def test_a_grey_or_whole_file_loads_as_rgb(tmp_path):
    pano = vc.load_pano(write_jpeg(tmp_path / 'p.jpg', PANO[..., 0]), str(W) + '.0', H)
    assert pano.pixels.shape == (H, W, 3) and not pano.truncated


@pytest.mark.parametrize('stored,recorded', [
    ((W, H), COVERED),                      # a whole-looking file of a smaller pano: black filler right and below
    ((W // 2, H // 2), (W, H)),             # a half-size copy, which may be of a truncated file
    ((6656, 3328), (8192, 4096)),           # 13:16 again, but not the size that was explained
    ((COVERED[0], COVERED[1]), (2 * W, 2 * H)),
])
def test_any_other_size_is_a_dims_mismatch_and_is_not_decoded(small_truncation, tmp_path, monkeypatch, stored, recorded):
    pixels = np.zeros((stored[1], stored[0]), np.uint8)
    path = write_jpeg(tmp_path / 'p.jpg', pixels)
    monkeypatch.setattr(Image, 'open', lambda *a, **k: pytest.fail('decoded a file it should refuse'))
    for call in (lambda: vc.load_pano(path, *recorded), lambda: vc.frame_pano(pixels, *recorded)):
        with pytest.raises(store.PanoDimsMismatch) as caught:
            call()
        assert (caught.value.stored, caught.value.expected) == (stored, recorded)


def test_a_recorded_size_that_is_not_two_to_one(tmp_path):
    path = write_jpeg(tmp_path / 'p.jpg', PANO)
    for size in ((W, W), (W, H // 2)):
        with pytest.raises(vc.NotEquirect):
            vc.load_pano(path, *size)
        with pytest.raises(vc.NotEquirect):
            vc.frame_pano(np.zeros(size[::-1], np.uint8), *size)


def test_how_far_from_two_to_one_a_recorded_size_may_be():
    for width in (1995, 2000, 2005):
        assert vc.frame_pano(np.zeros((1000, width), np.uint8), width, 1000).width == width
    for width in (1980, 2020, 2300):
        with pytest.raises(vc.NotEquirect):
            vc.frame_pano(np.zeros((1000, width), np.uint8), width, 1000)


@pytest.mark.parametrize('size', [(None, None), (W, None), ('', H), (float('nan'), H), (-W, -H)])
def test_an_unknown_recorded_size_is_a_bad_argument_never_a_guess(tmp_path, size):
    path = write_jpeg(tmp_path / 'p.jpg', PANO)
    with pytest.raises(ValueError) as caught:
        vc.load_pano(path, *size)
    assert not isinstance(caught.value, store.UnusablePano)


def test_unreadable_bytes_are_typed_and_file_system_errors_are_not(tmp_path):
    good = io.BytesIO()
    Image.fromarray(PANO).save(good, 'JPEG')
    broken = tmp_path / 'broken.jpg'
    for data in (b'not a jpeg', b'', good.getvalue()[:len(good.getvalue()) // 2]):
        broken.write_bytes(data)
        with pytest.raises(vc.PanoUnreadable) as caught:
            vc.load_pano(str(broken), W, H)
        assert isinstance(caught.value, store.UnusablePano) and isinstance(caught.value, OSError)
        assert 'broken.jpg' in str(caught.value)
    with pytest.raises(FileNotFoundError):
        vc.load_pano(str(tmp_path / 'absent.jpg'), W, H)


def test_a_header_over_the_pixel_ceiling_is_typed(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'MAX_PANO_PIXELS', W * H - 1)
    with pytest.raises(vc.PanoUnreadable, match='ceiling'):
        vc.load_pano(write_jpeg(tmp_path / 'p.jpg', PANO), W, H)


def test_every_refusal_is_one_type_and_still_a_value_error():
    for error in (store.PanoDimsMismatch, vc.NotEquirect, vc.PanoUnreadable, vc.TooMuchMissing):
        assert issubclass(error, store.UnusablePano) and issubclass(error, ValueError)


def test_every_refusal_comes_back_from_a_real_process_pool(tmp_path):
    """An exception that cannot be unpickled breaks the pool: the parent gets BrokenProcessPool for every job."""
    bad = tmp_path / 'bad.jpg'
    bad.write_bytes(b'not a jpeg')
    small = write_jpeg(tmp_path / 'small.jpg', PANO[::2, ::2])
    truncated = vc.PanoFrame(np.zeros((64, 128), np.uint8), (104, 52))
    view = g.View(146.25, -30, 90, 32, 32)
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context('spawn')) as pool:
        def refusal(kind, call, *args):
            error = pool.submit(call, *args).exception(timeout=120)
            assert type(error) is kind
            return error
        error = refusal(vc.TooMuchMissing, vc.cut_view, truncated, view)
        assert error.limit == 0.25 and 0.6 < error.share < 0.7
        assert str(error) == str(vc.TooMuchMissing(error.share, 0.25))
        error = refusal(store.PanoDimsMismatch, vc.load_pano, small, W, H)
        assert (error.path, error.expected, error.stored) == (small, (W, H), (W // 2, H // 2))
        assert str(error) == str(store.PanoDimsMismatch(small, (W, H), (W // 2, H // 2)))
        assert 'bad.jpg' in str(refusal(vc.PanoUnreadable, vc.load_pano, str(bad), W, H))
        assert '2:1' in str(refusal(vc.NotEquirect, vc.load_pano, small, W, W))
        assert pool.submit(vc.cut_view, truncated, view, None, 1).result(timeout=120).image.shape == (32, 32)


# ----------------------------------------------------------------------------- the cutters it replaces

def labeler_view(img, heading, pitch, size, fov):
    """sidewalk-auto-labeler a42a8f7: scripts/footway_segmentation.py's tile_rotation, tile_pixel_dirs,
    dirs_to_equirect and sample_bilinear, which nosidewalk_columbus_render, ns_teacher_render and
    ns_stretch_render vendor."""
    a, p = math.radians(heading), math.radians(pitch)
    r_pitch = np.array([[1, 0, 0], [0, math.cos(p), math.sin(p)], [0, -math.sin(p), math.cos(p)]])
    r_yaw = np.array([[math.cos(a), 0, math.sin(a)], [0, 1, 0], [-math.sin(a), 0, math.cos(a)]])
    f = (size / 2) / math.tan(math.radians(fov) / 2)
    c = np.arange(size) + 0.5 - size / 2
    xc, yc = np.meshgrid(c / f, -c / f)
    cam = np.stack([xc, yc, np.ones_like(xc)], axis=-1)
    cam /= np.linalg.norm(cam, axis=-1, keepdims=True)
    d = cam @ (r_yaw @ r_pitch).T
    h, w = img.shape[:2]
    px = np.mod(0.5 + np.arctan2(d[..., 0], d[..., 2]) / (2 * math.pi), 1.0) * w - 0.5
    py = np.clip((0.5 - np.arcsin(np.clip(d[..., 1], -1.0, 1.0)) / math.pi) * h - 0.5, 0, h - 1)
    x0, y0 = np.floor(px).astype(np.int64), np.floor(py).astype(np.int64)
    fx, fy = (px - x0)[..., None], (py - y0)[..., None]
    y1 = np.minimum(y0 + 1, h - 1)
    top = img[y0, x0 % w] * (1 - fx) + img[y0, (x0 + 1) % w] * fx
    low = img[y1, x0 % w] * (1 - fx) + img[y1, (x0 + 1) % w] * fx
    return np.clip(np.rint(top * (1 - fy) + low * fy), 0, 255).astype(np.uint8)


@pytest.mark.parametrize('yaw,pitch', [(0, -30), (180, -30), (-179.7, 15), (75, -80), (200, 60)])
def test_it_agrees_with_the_labelers_cutter(yaw, pitch):
    """To one grey level, on a few pixels in a million: the labeler interpolates in float64, the package in float32."""
    ours = vc.cut_view(vc.frame_pano(PANO, W, H), g.View(yaw, pitch, 90, 512, 512)).image
    theirs = labeler_view(PANO, yaw, pitch, 512, 90)
    assert np.abs(ours.astype(int) - theirs).max() <= 1 and (ours != theirs).mean() < 1e-4


@pytest.mark.parametrize('yaw,pitch', [(0, -30), (180, -30), (-120, 45)])
def test_it_agrees_with_rampnets_point_mapping(yaw, pitch):
    """RampNet e7b0292 scripts/model_comparison/equirect_tiling.perspective_point_to_equirect: (u, v) in [0, 1]."""
    view = g.View(yaw, pitch, 90, 1024, 768)
    lon, lat = math.radians(yaw), math.radians(pitch)
    fwd = np.array([math.cos(lat) * math.sin(lon), math.sin(lat), math.cos(lat) * math.cos(lon)])
    right = np.cross([0.0, 1.0, 0.0], fwd) / math.cos(lat)
    up = np.cross(fwd, right)
    for u, v in [(0, 0), (1, 1), (0.5, 0.5), (0.2, 0.9)]:
        d = fwd + (2 * u - 1) * right + (1 - 2 * v) * math.tan(math.radians(view.fov_v_deg) / 2) * up
        d /= np.linalg.norm(d)
        x, y = g.view_px_to_pano_px(u * view.width, v * view.height, view, 1, 1)
        assert abs((x - math.atan2(d[0], d[2]) / (2 * math.pi)) % 1 - 0.5) < 1e-12
        assert y == pytest.approx(0.5 - math.asin(d[1]) / math.pi, abs=1e-12)


def old_production_grid(yaw, pitch, fov, width, height, w, h):
    """RampNet e7b0292 rampnet/gsv.py's equirectangular_to_perspective, in numpy: the source pixel it samples, in
    the centre = i + 0.5 convention. sidewalk-validator-ai and sidewalk-ai-api used it until 2026-10."""
    t = math.tan(math.radians(fov / 2))
    t_v = math.tan(math.radians(fov * height / width / 2))
    right, down = np.meshgrid(np.linspace(-t, t, width), np.linspace(-t_v, t_v, height))
    norm = np.sqrt(1 + right ** 2 + down ** 2)
    fwd, r, up = g._basis(yaw, pitch)
    d = (fwd + right[..., None] * r - down[..., None] * up) / norm[..., None]
    lon, lat = np.arctan2(d[..., 0], d[..., 1]), np.arcsin(d[..., 2])
    return (lon / np.pi + 1) * (w - 1) / 2 + 0.5, h - (lat / (np.pi / 2) + 1) * (h - 1) / 2 + 0.5


def test_how_the_old_production_cutter_differs():
    """It samples one source row low, and treats a tall view's vertical field of view as linear in the angle."""
    view = g.View(0, 0, 90, 512, 512)
    _, ours = g.sampling_grid(view, None, W, H)
    _, theirs = old_production_grid(0, 0, 90, 512, 512, W, H)
    assert (theirs - ours).mean() == pytest.approx(1.0, abs=1e-6) and np.abs(theirs - ours).max() < 1.5
    _, ours = g.sampling_grid(g.View(0, 0, 90, 512, 256), None, W, H)
    _, theirs = old_production_grid(0, 0, 90, 512, 256, W, H)
    assert np.abs(theirs - ours).max() > 20
