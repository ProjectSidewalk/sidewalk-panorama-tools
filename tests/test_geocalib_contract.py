"""The one contract test for GeoCalib, the dependency sidewalk_panorama_tools.image_tilt does not install (#270).

What image_tilt relies on, checked against the real package with random weights (no checkpoint, no network):
``GeoCalib.calibrate`` takes a (B, 3, H, W) batch and a ``priors={'focal': (B,)}`` and returns ``gravity.vec3d``
(B, 3) and ``roll_uncertainty`` / ``pitch_uncertainty`` (B,); and the camera frame those vectors are in is (right,
down, forward), which ``perspective_fields.get_latitude_field`` pins: an up leaning toward +x raises the horizon's
latitude on the image's right edge and lowers it on the left, and an up leaning forward raises it at the centre.
image_tilt.camera_up_to_rfu converts from exactly that frame.

Skipped when geocalib is not importable, which is the gated CI jobs' case; the weekly job (tests-latest.yml)
installs GeoCalib at the pinned commit and sets ``SIDEWALK_REQUIRE_GEOCALIB=1``, which turns the skip into a
failure so a broken install cannot pass as skipped.
"""

import math
import os

import pytest

if os.environ.get('SIDEWALK_REQUIRE_GEOCALIB'):
    import geocalib  # noqa: F401  (a hard import: a broken install fails here)
    import torch
else:
    torch = pytest.importorskip('torch')
    pytest.importorskip('geocalib')

from geocalib import extractor  # noqa: E402
from geocalib.camera import Pinhole  # noqa: E402
from geocalib.geocalib import GeoCalib as Network  # noqa: E402
from geocalib.gravity import Gravity  # noqa: E402
from geocalib.perspective_fields import get_latitude_field  # noqa: E402
from geocalib.utils import ImagePreprocessor  # noqa: E402

from sidewalk_panorama_tools import image_tilt as it  # noqa: E402


def random_weights_model():
    """upstream's extractor.GeoCalib, built as its __init__ builds it but with the network's random initial
    weights instead of a checkpoint (its __init__ always loads one)."""
    torch.manual_seed(0)
    m = extractor.GeoCalib.__new__(extractor.GeoCalib)
    torch.nn.Module.__init__(m)
    m.model = Network().eval()
    m.image_processor = ImagePreprocessor({'resize': 320, 'edge_divisible_by': 32})
    return m


def test_calibrate_takes_the_batch_and_the_focal_prior_and_returns_what_image_tilt_reads():
    m = random_weights_model()
    batch = torch.rand(4, 3, it.VIEW_SIZE_PX, it.VIEW_SIZE_PX, generator=torch.Generator().manual_seed(1))
    with torch.no_grad():
        res = m.calibrate(batch, priors={'focal': torch.full((4,), it.FOCAL_PX)})
    assert tuple(res['gravity'].vec3d.shape) == (4, 3)
    assert tuple(res['roll_uncertainty'].reshape(-1).shape) == (4,)
    assert tuple(res['pitch_uncertainty'].reshape(-1).shape) == (4,)


def latitude_deg(up_cam):
    cam = Pinhole.from_dict({'height': torch.tensor([512.0]), 'width': torch.tensor([512.0]),
                             'f': torch.tensor([it.FOCAL_PX])})
    lat = get_latitude_field(cam, Gravity(torch.tensor([up_cam], dtype=torch.float32))).reshape(512, 512)
    return lambda row, col: math.degrees(float(lat[row, col]))


def test_level_is_minus_y():
    lat = latitude_deg([0.0, -1.0, 0.0])
    assert abs(lat(256, 5)) < 1e-4 and abs(lat(256, 506)) < 1e-4 and abs(lat(256, 256)) < 1e-4


def test_an_up_leaning_toward_plus_x_is_toward_the_images_right():
    a = 0.17
    lat = latitude_deg([math.sin(a), -math.cos(a), 0.0])
    assert lat(256, 506) > 5.0 and lat(256, 5) < -5.0 and abs(lat(256, 256)) < 1e-3


def test_an_up_leaning_toward_plus_z_is_forward():
    a = 0.17
    lat = latitude_deg([0.0, -math.cos(a), math.sin(a)])
    assert lat(256, 256) == pytest.approx(math.degrees(a), abs=0.05)


def test_the_two_agree_with_image_tilts_conversion():
    # +x in view 0 is bearing 90 and +z is bearing 0 (tests/test_image_tilt.py test 4 holds the rest).
    a = 0.17
    assert it.tilt_and_direction(it.camera_up_to_rfu([math.sin(a), -math.cos(a), 0.0], 0.0))[1] == \
        pytest.approx(90.0, abs=1e-9)
    assert it.tilt_and_direction(it.camera_up_to_rfu([0.0, -math.cos(a), math.sin(a)], 0.0))[1] == \
        pytest.approx(0.0, abs=1e-9)
