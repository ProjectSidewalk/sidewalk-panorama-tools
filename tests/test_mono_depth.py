"""sidewalk_panorama_tools.mono_depth without torch or OpenCV: the crop rule, the pins, the vendored tree (#222 step 3).

The `6100 / depth` rule and its box arithmetic are numpy-only, so every test here runs on the base install. The
wrapper's own tests, which need torch, torchvision and OpenCV, are in tests/test_mono_depth_torch.py.

Test 5 holds the box and resize arithmetic against line-by-line transcriptions of the two consumer copies it
replaces: sidewalk-validator-ai's `centre_crop` (data_generation.py at 99310d8) and sidewalk-ai-api's request
handler (main.py at the repo root, f189264). Change a transcription only against a newer commit, and cite it.
"""

import hashlib
import inspect
import json
import math
import os
import re
import subprocess
import sys

import numpy as np
import pytest

from sidewalk_panorama_tools import mono_depth as md

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(REPO_ROOT, 'tests', 'fixtures', 'mono_depth')
VENDOR_MANIFEST = os.path.join(FIXTURES, 'vendor_manifest.json')
VENDOR_DIR = os.path.join(REPO_ROOT, 'sidewalk_panorama_tools', '_vendor', 'depth_anything_v2')


# ---------------------------------------------------------------------------------------------------------------------
# 1-3. crop_half_px
# ---------------------------------------------------------------------------------------------------------------------

class TestCropHalfPx:

    def test_the_rule(self):
        assert md.crop_half_px(10.0) == 610
        assert md.crop_half_px(61.0) == 100
        assert type(md.crop_half_px(10.0)) is int

    def test_a_float32_depth_gives_the_float64_answer_not_the_reciprocal_form(self):
        """RampNet's copy computes int((1 / d) * 6100) with d a float32: 6100 / 61 is exact, its reciprocal is not."""
        assert int((1 / np.float32(61.0)) * 6100) == 99      # the mutant, so the case below can tell them apart
        assert md.crop_half_px(np.float32(61.0)) == 100

    def test_a_float32_depth_is_converted_before_the_division(self):
        """An int divided by a float32 stays float32 (NEP 50), and here that moves the answer by one. The case above
        cannot see this mutant: 6100 / float32(61) is exact in float32 too."""
        d = np.float32(0.3000049293041229)
        assert int(6100 / d) == 20333                        # dropping float(): the mutant
        assert int((1 / d) * 6100) == 20333                  # the reciprocal form agrees with it here
        assert md.crop_half_px(d) == 20332

    def test_a_float64_reciprocal_is_not_the_rule_either(self):
        """Neither float32 case catches int((1 / float(d)) * 6100), which agrees with the rule on both. This does."""
        d = 6100 / 98
        assert int((1 / d) * 6100) == 97
        assert md.crop_half_px(d) == 98

    def test_truncation_not_rounding(self):
        """A quotient of 100.7, not 100.5: round() goes to the even neighbour at .5, so 100.5 would not tell them apart."""
        d = 6100 / 100.7
        assert 100.6 < 6100 / d < 100.8 and round(6100 / d) == 101
        assert md.crop_half_px(d) == 100

    def test_constant_is_keyword_only_and_defaults_to_6100(self):
        assert md.CROP_DEPTH_CONSTANT == 6100
        param = inspect.signature(md.crop_half_px).parameters['constant']
        assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default == md.CROP_DEPTH_CONSTANT
        with pytest.raises(TypeError):
            md.crop_half_px(10.0, 6100)
        assert md.crop_half_px(10.0, constant=5000) == 500

    @pytest.mark.parametrize('depth', [0, 0.0, -0.0, -1.0, -np.float32(2.0), math.nan, np.float32('nan'), math.inf,
                                       -math.inf, np.float64('inf'), None, True, False, np.bool_(True), '10',
                                       np.array([1.0, 2.0]), np.ones((2, 2)), [10.0], 1e-306],
                             ids=repr)
    def test_refuses_a_depth_that_cannot_size_a_crop(self, depth):
        with pytest.raises(ValueError):
            md.crop_half_px(depth)

    @pytest.mark.parametrize('depth', [math.nan, np.float32('nan'), math.inf, 0.0, -1.0], ids=repr)
    def test_the_depth_itself_is_refused_not_its_quotient(self, depth):
        """NaN would also fail the quotient check below; the message says which input was wrong."""
        with pytest.raises(ValueError, match='depth_m must be finite and positive'):
            md.crop_half_px(depth)

    def test_the_overflow_case_overflows_without_the_check(self):
        """Python's float division does not raise on overflow: 6100 / 1e-306 is inf, and int(inf) would raise
        OverflowError, not ValueError. The quotient check is what turns it into the documented refusal."""
        assert 6100 / 1e-306 == math.inf

    @pytest.mark.parametrize('constant', [0, -6100, math.nan, math.inf, None, True, '6100'], ids=repr)
    def test_refuses_a_constant_that_cannot_size_a_crop(self, constant):
        with pytest.raises(ValueError):
            md.crop_half_px(10.0, constant=constant)

    @pytest.mark.parametrize('depth', [10, np.int64(10), np.float16(10.0), np.float32(10.0), np.float64(10.0)],
                             ids=repr)
    def test_every_real_scalar_type(self, depth):
        assert md.crop_half_px(depth) == 610


# ---------------------------------------------------------------------------------------------------------------------
# 4. centre_depth_m
# ---------------------------------------------------------------------------------------------------------------------

class TestCentreDepth:

    def test_reads_h_half_w_half_of_a_2048_view(self):
        depth = np.zeros((2048, 2048), np.float32)
        depth[1024, 1024], depth[1023, 1024], depth[1024, 1023], depth[1023, 1023] = 7.0, 1.0, 2.0, 3.0
        got = md.centre_depth_m(depth)
        assert got == 7.0 and type(got) is float

    @pytest.mark.parametrize('shape, centre', [((6, 10), (3, 5)), ((10, 6), (5, 3)), ((5, 7), (2, 3))])
    def test_a_non_square_map_is_not_read_transposed(self, shape, centre):
        depth = np.arange(shape[0] * shape[1], dtype=np.float64).reshape(shape)
        assert md.centre_depth_m(depth) == float(depth[centre])
        assert depth[centre] != depth[centre[::-1]]           # so a transposed index reads another value

    @pytest.mark.parametrize('bad', [np.zeros(5), np.zeros((4, 4, 1)), np.zeros((4, 4, 2)), np.zeros((0, 4)), 3.0],
                             ids=repr)
    def test_refuses_anything_but_a_2d_map(self, bad):
        with pytest.raises(ValueError, match='depth_map must be'):      # the check, not a later unpacking error
            md.centre_depth_m(bad)


# ---------------------------------------------------------------------------------------------------------------------
# 5. crop_box and resized_dims against the two consumer copies
# ---------------------------------------------------------------------------------------------------------------------

def validator_centre_crop(view_shape, crop_half, long_side=640):
    """sidewalk-validator-ai data_generation.py centre_crop at 99310d8, line by line, minus cv2.resize: the box, the
    clipped flag, and the size it resizes to. CROP_LONG_SIDE is 640 there."""
    view_img = np.zeros(view_shape, np.uint8)
    img_h, img_w = view_img.shape[:2]
    center_x, center_y = img_w // 2, img_h // 2
    start_x = max(0, center_x - crop_half)
    start_y = max(0, center_y - crop_half)
    end_x = min(img_w, center_x + crop_half)
    end_y = min(img_h, center_y + crop_half)
    clipped = (center_x - crop_half < 0 or center_y - crop_half < 0 or center_x + crop_half > img_w
               or center_y + crop_half > img_h)
    region = view_img[start_y:end_y, start_x:end_x]
    crop_height, crop_width = region.shape[:2]
    if crop_width == 0 or crop_height == 0:
        raise ValueError(f"empty crop (crop_half {crop_half})")
    if crop_width > crop_height:
        resize_width, resize_height = long_side, int(long_side * crop_height / crop_width)
    else:
        resize_width, resize_height = int(long_side * crop_width / crop_height), long_side
    return (start_x, start_y, end_x, end_y, bool(clipped)), (resize_width, resize_height)


def validator_depth_sized_crop(view_shape, depth_m, constant=6100):
    """The same file's depth_sized_crop: the half-width it passes on."""
    if not np.isfinite(depth_m) or depth_m <= 0:
        raise ValueError(f"bad depth {depth_m}")
    return int(constant / depth_m)


def api_crop(view_shape, depth_at_label):
    """sidewalk-ai-api main.py (repo root) at f189264, the crop after predict_depth, line by line minus
    cv2.resize. The API keeps no clipped flag."""
    perspective_image = np.zeros(view_shape, np.uint8)
    center_x, center_y = perspective_image.shape[1] // 2, perspective_image.shape[0] // 2
    img_h, img_w = perspective_image.shape[:2]
    depth_at_label = float(depth_at_label)
    if not math.isfinite(depth_at_label) or depth_at_label <= 0:
        raise ValueError(f"bad depth {depth_at_label} at the label: cannot size the crop")
    crop_size_half = int(6100 / depth_at_label)
    start_x = max(0, center_x - crop_size_half)
    start_y = max(0, center_y - crop_size_half)
    end_x = min(img_w, center_x + crop_size_half)
    end_y = min(img_h, center_y + crop_size_half)
    crop_height, crop_width = perspective_image[start_y:end_y, start_x:end_x].shape[:2]
    if crop_width > crop_height:
        resize_width, resize_height = 640, int(640 * crop_height / crop_width)
    else:
        resize_width, resize_height = int(640 * crop_width / crop_height), 640
    return crop_size_half, (start_x, start_y, end_x, end_y), (resize_width, resize_height)


SWEEP_DEPTHS = sorted(set(np.geomspace(0.3, 80.0, 400).tolist() + [0.3, 1.0, 2.5, 3.0, 5.9, 5.96, 6.0, 10.0, 80.0]
                          + [6100 / k for k in (1, 2, 3, 640, 1023, 1024, 1025, 2047, 2048, 2049)]))
VIEW_SHAPES = [(2048, 2048, 3), (2048, 2048), (1024, 1024, 3), (1024, 2048, 3), (2048, 1024, 3), (1500, 1000, 3),
               (2047, 2047, 3), (3, 5, 3)]


class TestCropBoxMatchesTheConsumers:

    @pytest.mark.parametrize('shape', VIEW_SHAPES, ids=str)
    def test_sweep_against_both_transcriptions(self, shape):
        h, w = shape[:2]
        for depth in SWEEP_DEPTHS:
            half = md.crop_half_px(depth)
            assert half == validator_depth_sized_crop(shape, depth)
            box, dims = validator_centre_crop(shape, half)
            assert md.crop_box(half, w, h) == box, (shape, depth, half)
            assert md.resized_dims(box[2] - box[0], box[3] - box[1]) == dims, (shape, depth, half)
            api_half, api_box, api_dims = api_crop(shape, depth)
            assert (api_half, api_box, api_dims) == (half, box[:4], dims), (shape, depth)

    def test_the_whole_view_is_not_clipped_and_one_more_pixel_is(self):
        assert md.crop_box(1024, 2048, 2048) == (0, 0, 2048, 2048, False)
        assert md.crop_box(1025, 2048, 2048) == (0, 0, 2048, 2048, True)
        assert validator_centre_crop((2048, 2048, 3), 1024)[0] == (0, 0, 2048, 2048, False)
        assert validator_centre_crop((2048, 2048, 3), 1025)[0] == (0, 0, 2048, 2048, True)

    def test_clipped_is_a_bool(self):
        assert md.crop_box(300, 2048, 2048) == (724, 724, 1324, 1324, False)
        assert type(md.crop_box(300, 2048, 2048)[4]) is bool

    @pytest.mark.parametrize('half', [0, -1, 1.5, None, True, '3', np.float64(3.0)], ids=repr)
    def test_refuses_a_half_width_below_one_or_not_an_integer(self, half):
        with pytest.raises(ValueError):
            md.crop_box(half, 2048, 2048)

    def test_a_zero_half_width_is_what_the_validator_refuses_too(self):
        with pytest.raises(ValueError):
            validator_centre_crop((2048, 2048, 3), 0)

    def test_numpy_integers_are_integers(self):
        assert md.crop_box(np.int64(300), np.int32(2048), 2048) == (724, 724, 1324, 1324, False)

    @pytest.mark.parametrize('w, h', [(0, 2048), (2048, 0), (-1, 5), (2048.0, 2048), (True, 3)])
    def test_refuses_a_frame_that_is_not_positive_integers(self, w, h):
        with pytest.raises(ValueError):
            md.crop_box(1, w, h)

    def test_resized_dims(self):
        assert md.resized_dims(600, 600) == (640, 640)
        assert md.resized_dims(2048, 1024) == (640, 320)
        assert md.resized_dims(1000, 1500) == (426, 640)
        assert md.resized_dims(1000, 1500, long_side=100) == (66, 100)
        assert md.CROP_LONG_SIDE_PX == 640
        assert inspect.signature(md.resized_dims).parameters['long_side'].default == md.CROP_LONG_SIDE_PX

    @pytest.mark.parametrize('w, h', [(1, 2000), (2000, 1), (0, 5), (5, 0), (1.0, 5)])
    def test_resized_dims_refuses_a_size_that_would_resize_to_nothing(self, w, h):
        with pytest.raises(ValueError):
            md.resized_dims(w, h)

    def test_the_view_the_constant_is_defined_on(self):
        assert (md.VIEW_SIZE_PX, md.VIEW_FOV_DEG) == (2048, 90.0)


# ---------------------------------------------------------------------------------------------------------------------
# 6. Import hygiene and the missing-dependency messages
# ---------------------------------------------------------------------------------------------------------------------

HYGIENE_SCRIPT = r'''
import sys
sys.path.insert(0, sys.argv[1])
import numpy as np
import sidewalk_panorama_tools
assert 'sidewalk_panorama_tools.mono_depth' not in sys.modules, 'the package imported mono_depth'
from sidewalk_panorama_tools import mono_depth as md
heavy = sorted(m for m in sys.modules if m.split('.')[0] in ('torch', 'cv2', 'torchvision', 'huggingface_hub')
               or m.startswith('sidewalk_panorama_tools._vendor'))
assert not heavy, heavy
assert md.crop_half_px(10.0) == 610 and md.crop_box(610, 2048, 2048)[:4] == (414, 414, 1634, 1634)
for name in ('torch', 'torchvision', 'cv2', 'huggingface_hub'):
    sys.modules[name] = None
try:
    md.DepthEstimator()
except ImportError as e:
    assert '[depth]' in str(e), e
else:
    raise SystemExit('DepthEstimator() without torch did not raise ImportError')
try:
    md.centre_crop(np.zeros((8, 8, 3), np.uint8), 2)
except ImportError as e:
    assert 'opencv-python' in str(e) and 'opencv-python-headless' in str(e), e
else:
    raise SystemExit('centre_crop without cv2 did not raise ImportError')
print('ok')
'''


def test_importing_the_module_loads_no_heavy_dependency():
    r = subprocess.run([sys.executable, '-c', HYGIENE_SCRIPT, REPO_ROOT], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == 'ok', r.stdout + r.stderr


class TestMissingDependencies:
    """The same arms in-process, so the coverage gate sees them (a None in sys.modules makes the import raise)."""

    def test_the_wrapper_names_the_extra_without_torch(self, monkeypatch):
        monkeypatch.setitem(sys.modules, 'torch', None)
        with pytest.raises(ImportError, match=re.escape('[depth]')):
            md.DepthEstimator()

    def test_the_wrapper_names_the_extra_without_torchvision(self, monkeypatch):
        pytest.importorskip('torch')
        monkeypatch.setitem(sys.modules, 'torchvision', None)
        with pytest.raises(ImportError, match=re.escape('[depth]')) as e:
            md.DepthEstimator()
        assert 'torchvision' in str(e.value)       # not fetch_checkpoint's message, which names the extra too

    def test_the_wrapper_names_both_opencv_builds_without_cv2(self, monkeypatch):
        pytest.importorskip('torch')
        pytest.importorskip('torchvision')
        monkeypatch.setitem(sys.modules, 'cv2', None)
        with pytest.raises(ImportError) as e:
            md.DepthEstimator()
        assert 'opencv-python' in str(e.value) and 'opencv-python-headless' in str(e.value)

    def test_the_crop_names_both_opencv_builds_without_cv2(self, monkeypatch):
        monkeypatch.setitem(sys.modules, 'cv2', None)
        for call in (lambda: md.centre_crop(np.zeros((8, 8, 3), np.uint8), 2),
                     lambda: md.depth_sized_crop(np.zeros((8, 8, 3), np.uint8), 3050.0)):
            with pytest.raises(ImportError) as e:
                call()
            assert 'opencv-python' in str(e.value) and 'opencv-python-headless' in str(e.value)

    def test_fetch_checkpoint_names_the_extra_without_the_hub_library(self, monkeypatch):
        monkeypatch.setitem(sys.modules, 'huggingface_hub', None)
        with pytest.raises(ImportError, match=re.escape('[depth]')):
            md.fetch_checkpoint()

    def test_an_unknown_encoder_is_refused_before_any_import(self, monkeypatch):
        for name in ('torch', 'torchvision', 'cv2', 'huggingface_hub'):
            monkeypatch.setitem(sys.modules, name, None)
        for call in (lambda: md.DepthEstimator('vitg'), lambda: md.fetch_checkpoint('vitg'),
                     lambda: md.DepthEstimator(encoder='VITB'),
                     lambda: md.DepthEstimator(['vitb']), lambda: md.fetch_checkpoint(['vitb'])):  # not TypeError
            with pytest.raises(ValueError, match='encoder'):
                call()


# ---------------------------------------------------------------------------------------------------------------------
# 7. The pins, and the one default
# ---------------------------------------------------------------------------------------------------------------------

class TestPins:

    def test_three_encoders_and_one_default(self):
        assert set(md.CHECKPOINTS) == {'vits', 'vitb', 'vitl'} == set(md.MODEL_CONFIGS)
        assert md.DEFAULT_ENCODER == 'vitb'
        for fn in (md.DepthEstimator.__init__, md.fetch_checkpoint):
            assert inspect.signature(fn).parameters['encoder'].default == md.DEFAULT_ENCODER, fn

    def test_the_model_constants(self):
        assert (md.DATASET, md.MAX_DEPTH_M, md.INPUT_SIZE) == ('vkitti', 80, 518)
        assert md.UPSTREAM_COMMIT == 'a561b849ebae10a6f5ef49e26c83cbbcd36c71bf'

    def test_the_model_configs_are_upstreams(self):
        """metric_depth/run.py at the vendored commit, its model_configs table minus vitg."""
        assert md.MODEL_CONFIGS == {
            'vits': {'encoder': 'vits', 'features': 64, 'out_channels': [48, 96, 192, 384]},
            'vitb': {'encoder': 'vitb', 'features': 128, 'out_channels': [96, 192, 384, 768]},
            'vitl': {'encoder': 'vitl', 'features': 256, 'out_channels': [256, 512, 1024, 1024]},
        }

    @pytest.mark.parametrize('encoder', ['vits', 'vitb', 'vitl'])
    def test_every_pin_is_a_commit_and_a_digest(self, encoder):
        ck = md.CHECKPOINTS[encoder]
        assert re.fullmatch(r'[0-9a-f]{40}', ck.revision), ck.revision      # never a branch name such as 'main'
        assert re.fullmatch(r'[0-9a-f]{64}', ck.sha256), ck.sha256
        assert isinstance(ck.size, int) and not isinstance(ck.size, bool) and ck.size > 0
        assert ck.filename == 'depth_anything_v2_metric_vkitti_%s.pth' % encoder
        assert ck.repo_id.startswith('depth-anything/Depth-Anything-V2-Metric-VKITTI-')

    def test_the_default_pin_is_the_file_the_real_run_used(self):
        """Read from the Hub on 2026-12-08, and the file downloaded at this revision hashed to this digest
        (tests/fixtures/mono_depth/manifest.json records the real run)."""
        assert md.CHECKPOINTS['vitb'] == md.Checkpoint(
            'depth-anything/Depth-Anything-V2-Metric-VKITTI-Base', 'depth_anything_v2_metric_vkitti_vitb.pth',
            'e96fd0c8cedf1825a55b9c61309f754982948df0',
            '4dad67a7cc10b462bca48e6b8569c762b8eb3c1adada170a3851a6d3ba37bb3e', 389964656)

    def test_the_pin_table_is_read_only(self):
        with pytest.raises(TypeError):
            md.CHECKPOINTS['vitg'] = md.CHECKPOINTS['vitl']


# ---------------------------------------------------------------------------------------------------------------------
# 8. The vendored tree is upstream's, byte for byte
# ---------------------------------------------------------------------------------------------------------------------

def git_blob_id(data):
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


@pytest.fixture(scope='module')
def vendor_manifest():
    with open(VENDOR_MANIFEST, encoding='utf-8') as f:
        return json.load(f)


class TestTheVendoredTree:

    def test_the_manifest_is_for_the_pinned_commit(self, vendor_manifest):
        assert vendor_manifest['commit'] == md.UPSTREAM_COMMIT
        assert vendor_manifest['repo'] == md.UPSTREAM_REPO
        assert vendor_manifest['subtree'] == 'metric_depth/depth_anything_v2'
        assert len(vendor_manifest['files']) == 12

    def test_every_file_is_upstreams(self, vendor_manifest):
        for rel, want in vendor_manifest['files'].items():
            with open(os.path.join(VENDOR_DIR, *rel.split('/')), 'rb') as f:
                data = f.read()
            assert (len(data), hashlib.sha256(data).hexdigest(), git_blob_id(data)) == (
                want['size'], want['sha256'], want['git_blob']), rel

    def test_the_notice_file_is_upstreams(self, vendor_manifest):
        notice = vendor_manifest['notice']
        with open(os.path.join(VENDOR_DIR, notice['vendored_as']), 'rb') as f:
            data = f.read()
        assert (len(data), hashlib.sha256(data).hexdigest(), git_blob_id(data)) == (
            notice['size'], notice['sha256'], notice['git_blob'])

    def test_nothing_else_is_in_the_directory(self, vendor_manifest):
        expected = set(vendor_manifest['files']) | {vendor_manifest['notice']['vendored_as']}
        found = set()
        for dirpath, dirnames, filenames in os.walk(VENDOR_DIR):
            dirnames[:] = [d for d in dirnames if d != '__pycache__']
            for name in filenames:
                found.add(os.path.relpath(os.path.join(dirpath, name), VENDOR_DIR).replace(os.sep, '/'))
        assert found == expected

    def test_the_package_metadata_ships_the_notice_file(self, vendor_manifest):
        with open(os.path.join(REPO_ROOT, 'pyproject.toml'), encoding='utf-8') as f:
            text = f.read()
        notice = 'sidewalk_panorama_tools/_vendor/depth_anything_v2/' + vendor_manifest['notice']['vendored_as']
        assert re.search(r'^license-files = \[.*"%s".*\]$' % re.escape(notice), text, re.M), notice
        for pkg in ('sidewalk_panorama_tools._vendor', 'sidewalk_panorama_tools._vendor.depth_anything_v2',
                    'sidewalk_panorama_tools._vendor.depth_anything_v2.dinov2_layers',
                    'sidewalk_panorama_tools._vendor.depth_anything_v2.util'):
            assert '"%s"' % pkg in text, pkg

    def test_the_depth_extra_is_torch_torchvision_and_the_hub_and_not_opencv(self):
        """D6: OpenCV stays out of [depth] (both consumers pin opencv-python, so an extra naming either build would put
        two in one environment), and torchvision stays in (upstream's dpt.py imports it)."""
        try:
            import tomllib
        except ImportError:                     # Python 3.10, the package job: pytest itself depends on tomli there
            import tomli as tomllib
        from packaging.requirements import Requirement
        from packaging.utils import canonicalize_name

        with open(os.path.join(REPO_ROOT, 'pyproject.toml'), 'rb') as f:
            extras = tomllib.load(f)['project']['optional-dependencies']
        assert 'depth' in extras, 'pyproject.toml has no [depth] extra'
        names = sorted(canonicalize_name(Requirement(r).name) for r in extras['depth'])
        assert names == ['huggingface-hub', 'torch', 'torchvision']

    def test_git_never_normalises_its_line_endings(self, vendor_manifest):
        rels = sorted(vendor_manifest['files']) + [vendor_manifest['notice']['vendored_as']]
        paths = ['sidewalk_panorama_tools/_vendor/depth_anything_v2/' + rel for rel in rels]
        try:
            r = subprocess.run(['git', 'check-attr', 'text', '--'] + paths, cwd=REPO_ROOT,
                               capture_output=True, text=True, check=True)
        except (OSError, subprocess.CalledProcessError):
            pytest.skip('git is not available')
        attrs = dict(line.rsplit(': text: ', 1) for line in r.stdout.splitlines())
        assert {p: attrs[p] for p in paths if attrs[p] != 'unset'} == {}


# ---------------------------------------------------------------------------------------------------------------------
# 18. The Hub library still takes the four arguments the module passes (weekly job only: not installed in the gate)
# ---------------------------------------------------------------------------------------------------------------------

def test_hf_hub_download_still_takes_the_four_arguments():
    hub = pytest.importorskip('huggingface_hub')
    params = inspect.signature(hub.hf_hub_download).parameters
    for name in ('repo_id', 'filename', 'revision', 'cache_dir'):
        assert name in params, name


@pytest.mark.skipif(not (os.environ.get('SIDEWALK_LIVE_DEPTH_TESTS') and os.environ.get('SIDEWALK_LIVE_TILE_TESTS')),
                    reason='set SIDEWALK_LIVE_DEPTH_TESTS=1 and SIDEWALK_LIVE_TILE_TESTS=1 to check every pin against '
                           'the Hub; the second lifts the network guard, so in a whole-suite run it also turns on the '
                           'live tile tests (run this file alone to avoid them)')
@pytest.mark.parametrize('encoder', sorted(md.CHECKPOINTS))
def test_every_pin_is_the_hubs_file(encoder):
    """Opt-in, and the only check of the vits and vitl pins: the real runs load vitb alone. A wrong pin fails closed
    (CheckpointMismatchError on the first load), so this catches a typo before a consumer does. Reads file metadata
    only, no download."""
    hub = pytest.importorskip('huggingface_hub')
    ck = md.CHECKPOINTS[encoder]
    (info,) = hub.HfApi().get_paths_info(ck.repo_id, [ck.filename], revision=ck.revision)
    assert (info.size, info.lfs.sha256) == (ck.size, ck.sha256)


# ---------------------------------------------------------------------------------------------------------------------
# 17's data, checked without the checkpoint: the golden file says what it claims to (the live run is opt-in)
# ---------------------------------------------------------------------------------------------------------------------

def load_json(name):
    with open(os.path.join(FIXTURES, name), encoding='utf-8') as f:
        return json.load(f)


def load_capture_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location('mono_depth_capture', os.path.join(FIXTURES, 'capture.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)                 # stdlib only at module scope: torch is imported inside measure()
    return module


@pytest.fixture(scope='module')
def golden():
    return load_json('golden_depths.json')


class TestTheGoldenDepths:

    def test_it_was_captured_with_the_pins(self, golden):
        p = golden['provenance']
        ck = md.CHECKPOINTS[md.DEFAULT_ENCODER]
        assert (p['encoder'], p['checkpoint_revision'], p['checkpoint_sha256']) == (md.DEFAULT_ENCODER, ck.revision,
                                                                                   ck.sha256)
        assert (p['upstream_commit'], p['dataset'], p['max_depth_m'], p['input_size']) == (
            md.UPSTREAM_COMMIT, md.DATASET, md.MAX_DEPTH_M, md.INPUT_SIZE)
        assert p['device'] == 'cpu' and p['xformers'] is False

    def test_it_was_captured_from_the_committed_sample(self, golden):
        with open(os.path.join(REPO_ROOT, 'samples', 'sample_pano.jpg'), 'rb') as f:
            assert hashlib.sha256(f.read()).hexdigest() == golden['pano']['sha256']

    def test_every_candidate_is_recorded_once(self, golden):
        names = [r['name'] for r in golden['views'] + golden['near_boundary']]
        assert sorted(names) == sorted(c[0] for c in load_capture_module().CANDIDATES)

    def test_the_wrapper_equalled_upstream_on_every_view(self, golden):
        for row in golden['views'] + golden['near_boundary']:
            assert row['bitwise_equal_to_infer_image'] is True and row['rgb_equals_bgr'] is True, row['name']

    def test_the_half_widths_are_the_rule_and_the_split_is_the_tolerance(self, golden):
        capture = load_capture_module()
        tol = golden['tolerance_m']
        assert tol == 0.005
        for row in golden['views'] + golden['near_boundary']:
            assert row['crop_half_px'] == md.crop_half_px(row['centre_depth_m']), row['name']
        assert all(capture.stable(r['centre_depth_m'], tol) for r in golden['views'])
        assert not any(capture.stable(r['centre_depth_m'], tol) for r in golden['near_boundary'])
        assert len(golden['views']) >= 10

    def test_the_second_environment_measured_the_same_depths(self, golden):
        """torch 2.12.1 / OpenCV 5.1.0 / numpy 2.5 against the golden file's torch 2.13.0 / OpenCV 4.12.0: identical
        to the last bit on the capture machine. The tolerance rests on the validator's cross-version figure instead."""
        other = load_json('capture-torch2.12.1-cv2-5.1.0.json')
        assert (other['provenance']['torch'], other['provenance']['cv2']) == ('2.12.1+cpu', '5.1.0')
        mine = {r['name']: r['centre_depth_m'] for r in golden['views'] + golden['near_boundary']}
        theirs = {r['name']: r['centre_depth_m'] for r in other['views'] + other['near_boundary']}
        assert mine == theirs


def depths_by_name(capture):
    return {r['name']: r for r in capture['views'] + capture['near_boundary']}


class TestOtherMachines:
    """The same 16 views on other hardware (2026-12-09; reports/2026-12-08-mono-depth-wrapper-parity.md, "On a GPU").
    The golden file stays the CPU capture; these say how far another machine moves it. Every figure the report gives
    for them is asserted here, from the files."""

    FILES = ['capture-cuda-a40-torch2.13.0.json', 'capture-cuda-a40-torch2.13.0-run2.json',
             'capture-linux-cpu-torch2.13.0.json']

    def gap(self, golden, other, names=None):
        """The largest |depth difference| in metres over ``names`` (all 16 by default), and the views whose
        half-width the rule, recomputed from each file's own depth, gives differently."""
        mine, theirs = depths_by_name(golden), depths_by_name(other)
        assert set(mine) == set(theirs)
        names = list(mine) if names is None else names
        flips = [n for n in mine
                 if md.crop_half_px(theirs[n]['centre_depth_m']) != md.crop_half_px(mine[n]['centre_depth_m'])]
        return max(abs(theirs[n]['centre_depth_m'] - mine[n]['centre_depth_m']) for n in names), flips

    @pytest.mark.parametrize('name', FILES)
    def test_every_stored_half_width_is_the_rule_on_its_own_depth(self, name):
        for row in load_json(name)['views'] + load_json(name)['near_boundary']:
            assert row['crop_half_px'] == md.crop_half_px(row['centre_depth_m']), (name, row['name'])

    @pytest.mark.parametrize('name', FILES)
    def test_each_was_the_pinned_file_and_the_golden_files_code(self, golden, name):
        p, g = load_json(name)['provenance'], golden['provenance']
        for key in ('encoder', 'checkpoint_revision', 'checkpoint_sha256', 'upstream_commit', 'dataset', 'max_depth_m',
                    'input_size', 'cv2', 'numpy', 'xformers'):
            assert p[key] == g[key], (name, key)
        assert p['package_version'] == '1.4.0'

    def test_a_cuda_gpu_moves_every_depth_by_under_2_mm_and_flips_no_half_width(self, golden):
        gpu = load_json('capture-cuda-a40-torch2.13.0.json')
        p = gpu['provenance']
        assert (p['device'], p['gpu'], p['gpu_capability'], p['torch'], p['torchvision'], p['cuda'], p['cudnn'],
                p['driver']) == ('cuda', 'NVIDIA A40', [8, 6], '2.13.0+cu130', '0.28.0+cu130', '13.0', 92000,
                                 '580.196.11')
        assert (p['cudnn_allow_tf32'], p['matmul_allow_tf32'], p['cudnn_benchmark'], p['cudnn_deterministic']) == (
            True, False, False, False)                                              # PyTorch's defaults
        worst, flips = self.gap(golden, gpu)
        assert round(worst * 1000, 2) == 1.86 and worst <= golden['tolerance_m'] and flips == []
        worst_golden, _ = self.gap(golden, gpu, names=[r['name'] for r in golden['views']])
        assert round(worst_golden * 1000, 2) == 1.74
        mine = depths_by_name(golden)
        assert sum(r['centre_depth_m'] != mine[n]['centre_depth_m'] for n, r in depths_by_name(gpu).items()) == 16
        for r in gpu['views'] + gpu['near_boundary']:       # on the GPU too, the wrapper is upstream bit for bit
            assert r['bitwise_equal_to_infer_image'] is True and r['rgb_equals_bgr'] is True, r['name']

    def test_the_gpu_gave_the_same_depths_twice(self):
        one = load_json('capture-cuda-a40-torch2.13.0.json')
        two = load_json('capture-cuda-a40-torch2.13.0-run2.json')
        assert one['provenance'] == two['provenance']
        assert ({n: r['centre_depth_m'] for n, r in depths_by_name(one).items()}
                == {n: r['centre_depth_m'] for n, r in depths_by_name(two).items()})
        assert all(r['bitwise_equal_to_infer_image'] and r['rgb_equals_bgr'] for r in depths_by_name(two).values())

    def test_another_x86_64_cpu_moves_every_depth_by_under_a_tenth_of_a_mm(self, golden):
        """The GPU's node, on its CPU: Linux against the golden file's Windows, same versions but torch's CUDA build."""
        cpu = load_json('capture-linux-cpu-torch2.13.0.json')
        p = cpu['provenance']
        assert (p['device'], p['system'], p['machine'], p['torch'], p['torch_threads']) == (
            'cpu', 'Linux', 'x86_64', '2.13.0+cu130', 4)
        worst, flips = self.gap(golden, cpu)
        assert round(worst * 1000, 3) == 0.019 and flips == []
        mine = depths_by_name(golden)
        assert sum(r['centre_depth_m'] == mine[n]['centre_depth_m'] for n, r in depths_by_name(cpu).items()) == 3
        assert all(r['bitwise_equal_to_infer_image'] and r['rgb_equals_bgr'] for r in depths_by_name(cpu).values())
