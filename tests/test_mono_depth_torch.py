"""sidewalk_panorama_tools.mono_depth's wrapper and pixel crop: needs torch, torchvision and OpenCV (#222 step 3).

Both CI jobs install all three and fail an import step if any cannot import, so the skip below never hides a broken
install behind a green check (tests/test_constraints.py holds the steps in place).

Tests 9-15 run a stand-in model, as the suite stubs streetlevel: a module whose depth weights its three channels
differently, so channel order shows in the output. Test 16 runs upstream's real vits architecture, vendored, with
seeded random weights saved to a temp file, against upstream's own ``infer_image``. Test 17 is the real checkpoint and
is opt-in (``SIDEWALK_LIVE_DEPTH_TESTS=1``); tests/fixtures/mono_depth/capture.py wrote its golden values.

The Hugging Face library is never run here: every test that reaches it installs a stub module in its place.
"""

import hashlib
import inspect
import json
import os
import sys
import types

import numpy as np
import pytest

torch = pytest.importorskip('torch')
pytest.importorskip('torchvision')
cv2 = pytest.importorskip('cv2')

from sidewalk_panorama_tools import mono_depth as md  # noqa: E402
from sidewalk_panorama_tools._vendor.depth_anything_v2.dpt import DepthAnythingV2 as Upstream  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(REPO_ROOT, 'tests', 'fixtures', 'mono_depth')

CHANNEL_WEIGHTS = (0.2, 0.5, 0.3)


class StandIn(torch.nn.Module):
    """Takes upstream's constructor arguments, holds one weight per channel, and records what it was given."""

    built = []

    def __init__(self, encoder='vitl', features=256, out_channels=(256, 512, 1024, 1024), use_bn=False,
                 use_clstoken=False, max_depth=20.0):
        super().__init__()
        self.config = {'encoder': encoder, 'features': features, 'out_channels': list(out_channels),
                       'max_depth': max_depth}
        self.w = torch.nn.Parameter(torch.zeros(3))
        self.calls = []
        StandIn.built.append(self)

    def forward(self, x):
        self.calls.append({'device': x.device, 'grad': torch.is_grad_enabled(), 'input': x.detach().clone()})
        return (x * self.w[None, :, None, None]).sum(1) * 10 + 20      # no .to(): test 13 counts every move


def stand_in_weights():
    m = StandIn()
    with torch.no_grad():
        m.w.copy_(torch.tensor(CHANNEL_WEIGHTS))
    return m.state_dict()


def save_and_pin(tmp_path, monkeypatch, state, encoder='vitb', name='weights.pth'):
    """Save ``state`` to a temp file and patch the pin table so that file is ``encoder``'s pinned checkpoint."""
    path = tmp_path / name
    torch.save(state, str(path))
    data = path.read_bytes()
    pins = dict(md.CHECKPOINTS)
    pins[encoder] = md.Checkpoint('test/stand-in', name, '0' * 40, hashlib.sha256(data).hexdigest(), len(data))
    monkeypatch.setattr(md, 'CHECKPOINTS', types.MappingProxyType(pins))
    return path


@pytest.fixture
def stand_in(monkeypatch):
    """The vendored code with the model swapped for StandIn; upstream's transforms stay real."""
    StandIn.built.clear()
    real = md._vendored()
    monkeypatch.setattr(md, '_vendored', lambda: types.SimpleNamespace(
        DepthAnythingV2=StandIn, transform=real.transform, xformers=False))
    return StandIn


@pytest.fixture
def estimator(tmp_path, monkeypatch, stand_in):
    path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
    return md.DepthEstimator(checkpoint=path, device='cpu')


@pytest.fixture
def hub(monkeypatch):
    """A stub huggingface_hub: records every hf_hub_download call and returns whatever path the test sets."""
    module = types.ModuleType('huggingface_hub')
    module.calls = []
    module.returns = None

    def hf_hub_download(**kwargs):
        module.calls.append(kwargs)
        return module.returns

    module.hf_hub_download = hf_hub_download
    monkeypatch.setitem(sys.modules, 'huggingface_hub', module)
    return module


def random_rgb(h=60, w=90, seed=0):
    return np.random.default_rng(seed).integers(0, 256, (h, w, 3), dtype=np.uint8)


# ---------------------------------------------------------------------------------------------------------------------
# 9. The configuration
# ---------------------------------------------------------------------------------------------------------------------

class TestConfiguration:

    def test_the_default_is_vitb_at_80_m(self, estimator):
        assert StandIn.built[-1].config == {'encoder': 'vitb', 'features': 128, 'out_channels': [96, 192, 384, 768],
                                            'max_depth': 80}
        assert estimator.encoder == 'vitb'

    @pytest.mark.parametrize('encoder', ['vits', 'vitl'])
    def test_the_other_two_encoders_stay_selectable(self, tmp_path, monkeypatch, stand_in, encoder):
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights(), encoder=encoder)
        md.DepthEstimator(encoder, checkpoint=path, device='cpu')
        assert StandIn.built[-1].config == dict(md.MODEL_CONFIGS[encoder], max_depth=80)

    def test_an_unknown_encoder_touches_no_file_and_no_hub(self, hub, monkeypatch, tmp_path):
        monkeypatch.setattr(md, '_sha256', lambda path: pytest.fail('hashed a file'))
        monkeypatch.setattr(torch, 'load', lambda *a, **k: pytest.fail('loaded a file'))
        for encoder in ('vitg', 'ViTB', None, 3):
            with pytest.raises(ValueError, match='encoder'):
                md.DepthEstimator(encoder, checkpoint=tmp_path / 'absent.pth')
            with pytest.raises(ValueError, match='encoder'):
                md.DepthEstimator(encoder)
        assert hub.calls == []

    def test_the_constructor_has_no_way_around_the_pin(self):
        assert list(inspect.signature(md.DepthEstimator.__init__).parameters) == [
            'self', 'encoder', 'checkpoint', 'device', 'cache_dir']
        for name in ('checkpoint', 'device', 'cache_dir'):
            assert inspect.signature(md.DepthEstimator.__init__).parameters[name].kind is inspect.Parameter.KEYWORD_ONLY


# ---------------------------------------------------------------------------------------------------------------------
# 10-11. Where the file comes from, and the hash before the load
# ---------------------------------------------------------------------------------------------------------------------

class TestCheckpointResolution:

    def test_no_path_asks_the_hub_once_for_the_pinned_file(self, tmp_path, monkeypatch, stand_in, hub):
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        hub.returns = str(path)
        md.DepthEstimator(device='cpu', cache_dir=str(tmp_path / 'hub-cache'))
        ck = md.CHECKPOINTS['vitb']
        assert hub.calls == [{'repo_id': ck.repo_id, 'filename': ck.filename, 'revision': ck.revision,
                              'cache_dir': str(tmp_path / 'hub-cache')}]

    def test_fetch_checkpoint_returns_the_hub_path_after_hashing_it(self, tmp_path, monkeypatch, hub):
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        hub.returns = str(path)
        hashed = []
        real = md._sha256
        monkeypatch.setattr(md, '_sha256', lambda p: hashed.append(p) or real(p))
        assert md.fetch_checkpoint() == str(path)
        assert hashed == [str(path)]
        assert hub.calls[0]['cache_dir'] is None

    def test_a_cached_file_that_is_not_the_pin_is_refused(self, tmp_path, monkeypatch, stand_in, hub):
        """The Hub library does not re-hash a file already in its cache, so a corrupted or swapped one would load.
        The same size and one byte different: only the sha256 can see it."""
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        data = bytearray(path.read_bytes())
        data[-1] ^= 0xFF
        tampered = tmp_path / 'cached.pth'
        tampered.write_bytes(bytes(data))
        hub.returns = str(tampered)
        with pytest.raises(md.CheckpointMismatchError):
            md.fetch_checkpoint()
        with pytest.raises(md.CheckpointMismatchError):
            md.DepthEstimator(device='cpu')

    def test_a_given_path_makes_no_hub_call(self, tmp_path, monkeypatch, stand_in, hub):
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        md.DepthEstimator(checkpoint=path, device='cpu')
        md.DepthEstimator(checkpoint=str(path), device='cpu')
        assert hub.calls == []

    def test_a_given_path_with_a_cache_dir_is_refused(self, tmp_path, monkeypatch, stand_in, hub):
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        with pytest.raises(ValueError, match='cache_dir'):
            md.DepthEstimator(checkpoint=path, cache_dir=str(tmp_path))
        assert hub.calls == []

    def test_a_file_that_is_not_the_pin_is_refused_before_torch_load(self, tmp_path, monkeypatch, stand_in):
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        other = tmp_path / 'other.pth'
        state = stand_in_weights()
        state['w'] = state['w'] * 2
        torch.save(state, str(other))
        events = []
        real_hash, real_load = md._sha256, torch.load
        monkeypatch.setattr(md, '_sha256', lambda p: events.append('hash') or real_hash(p))
        monkeypatch.setattr(torch, 'load', lambda *a, **k: events.append('load') or real_load(*a, **k))
        with pytest.raises(md.CheckpointMismatchError):
            md.DepthEstimator(checkpoint=other, device='cpu')
        assert 'load' not in events
        events.clear()
        md.DepthEstimator(checkpoint=path, device='cpu')
        assert events == ['hash', 'load']

    def test_a_file_of_the_wrong_size_is_refused_without_hashing(self, tmp_path, monkeypatch, stand_in):
        save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        short = tmp_path / 'short.pth'
        short.write_bytes(b'x')
        monkeypatch.setattr(md, '_sha256', lambda p: pytest.fail('hashed a file of the wrong size'))
        with pytest.raises(md.CheckpointMismatchError, match='bytes'):
            md.DepthEstimator(checkpoint=short, device='cpu')

    def test_another_encoders_pinned_file_is_refused(self, tmp_path, monkeypatch, stand_in):
        """The pin is per encoder: vits's file passed for vitb is a mismatch, not a load."""
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights(), encoder='vits')
        with pytest.raises(md.CheckpointMismatchError):
            md.DepthEstimator('vitb', checkpoint=path, device='cpu')

    def test_a_missing_file_is_the_file_systems_error(self, tmp_path, monkeypatch, stand_in):
        save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        with pytest.raises(FileNotFoundError):
            md.DepthEstimator(checkpoint=tmp_path / 'absent.pth', device='cpu')

    def test_the_mismatch_is_a_value_error(self):
        assert issubclass(md.CheckpointMismatchError, ValueError)


# ---------------------------------------------------------------------------------------------------------------------
# 12-13. The load and the device
# ---------------------------------------------------------------------------------------------------------------------

class TestLoadAndDevice:

    def test_weights_only_and_eval_mode_with_the_files_weights(self, tmp_path, monkeypatch, stand_in):
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())
        seen = []
        real = torch.load
        monkeypatch.setattr(torch, 'load', lambda *a, **k: seen.append(k) or real(*a, **k))
        est = md.DepthEstimator(checkpoint=path, device='cpu')
        assert [k.get('weights_only') for k in seen] == [True]
        assert est.model.training is False
        assert torch.equal(est.model.w.detach(), torch.tensor(CHANNEL_WEIGHTS))
        assert {p.device for p in est.model.parameters()} == {torch.device('cpu')}
        assert est.device == torch.device('cpu')

    def test_only_the_models_device_is_touched(self, estimator, monkeypatch):
        """Upstream's image2tensor sends its input to cuda, else mps, whatever device the model is on. With both
        reported available and the model on the CPU, the one move the input makes is to the CPU."""
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: True)
        monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: True)
        moves = []
        real_to = torch.Tensor.to

        def spy(self, *args, **kwargs):
            moves.append((args, kwargs))
            return real_to(self, *args, **kwargs)

        monkeypatch.setattr(torch.Tensor, 'to', spy)
        estimator.infer(random_rgb(), color_order='RGB')
        monkeypatch.setattr(torch.Tensor, 'to', real_to)
        assert len(moves) == 1, moves
        assert torch.device(*moves[0][0]) == torch.device('cpu') and not moves[0][1]
        assert estimator.model.calls[-1]['device'] == torch.device('cpu')

    def test_the_model_and_the_input_go_to_the_requested_device(self, tmp_path, monkeypatch, stand_in):
        """CI has no GPU, so every other test here sees one device. PyTorch's ``meta`` device holds no data but has a
        device of its own, so a CPU-only run can see whether the weights, the input and the provenance all follow
        ``device`` (review 1 of PR 265: four mutants survived without this)."""
        path = save_and_pin(tmp_path, monkeypatch, stand_in_weights())

        class Recorder(StandIn):
            def forward(self, x):
                self.calls.append({'device': x.device})
                return torch.zeros(x.shape[0], x.shape[2], x.shape[3])     # a CPU tensor: meta has no data

        real = md._vendored()
        monkeypatch.setattr(md, '_vendored', lambda: types.SimpleNamespace(
            DepthAnythingV2=Recorder, transform=real.transform, xformers=False))
        seen = []
        real_load = torch.load
        monkeypatch.setattr(torch, 'load', lambda *a, **k: seen.append(k.get('map_location')) or real_load(*a, **k))
        est = md.DepthEstimator(checkpoint=path, device='meta')
        assert seen == ['cpu']                  # the file loads to the CPU, whatever device the model goes to
        assert {p.device.type for p in est.model.parameters()} == {'meta'}
        est.infer(random_rgb(), color_order='RGB')
        assert est.model.calls[-1]['device'].type == 'meta'
        assert est.provenance['device'] == 'meta'

    @pytest.mark.parametrize('cuda, mps, want', [(True, True, 'cuda'), (True, False, 'cuda'), (False, True, 'mps'),
                                                 (False, False, 'cpu')])
    def test_no_device_is_upstreams_order(self, monkeypatch, cuda, mps, want):
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: cuda)
        monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: mps)
        assert md._resolve_device(torch, None) == torch.device(want)
        assert md._resolve_device(torch, 'cpu') == torch.device('cpu')
        assert md._resolve_device(torch, torch.device('cpu')) == torch.device('cpu')


# ---------------------------------------------------------------------------------------------------------------------
# 14-15. infer
# ---------------------------------------------------------------------------------------------------------------------

class TestInfer:

    def test_color_order_is_a_required_keyword(self, estimator):
        rgb = random_rgb()
        with pytest.raises(TypeError):
            estimator.infer(rgb)
        with pytest.raises(TypeError):
            estimator.infer(rgb, 'RGB')
        for bad in ('rgb', 'bgr', 'RGBA', None, ''):
            with pytest.raises(ValueError, match='color_order'):
                estimator.infer(rgb, color_order=bad)
        with pytest.raises(TypeError):
            estimator.depth_at_centre(rgb)

    def test_the_same_pixels_in_either_order_give_the_same_depth(self, estimator):
        rgb = random_rgb()
        a = estimator.infer(rgb, color_order='RGB')
        b = estimator.infer(rgb[..., ::-1], color_order='BGR')                        # a negative-stride view
        c = estimator.infer(np.ascontiguousarray(rgb[..., ::-1]), color_order='BGR')
        assert np.array_equal(a, b) and np.array_equal(a, c)

    def test_the_wrong_order_gives_another_depth(self, estimator):
        """The stand-in weights its channels 0.2 / 0.5 / 0.3, so a wrapper that ignored color_order fails here."""
        rgb = random_rgb()
        assert not np.array_equal(estimator.infer(rgb, color_order='RGB'), estimator.infer(rgb, color_order='BGR'))

    def test_the_input_is_upstreams_image2tensor_bit_for_bit(self, estimator, monkeypatch):
        """What reaches the model is exactly what upstream's image2tensor builds: BGR to RGB, / 255, resized
        lower-bound to a multiple of 14 of at least 518 with INTER_CUBIC, ImageNet-normalised, channels first."""
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: False)      # keep upstream's device rule on the CPU
        monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: False)
        rgb = random_rgb(60, 90)
        bgr = np.ascontiguousarray(rgb[..., ::-1])
        want, size = Upstream.image2tensor(None, bgr, md.INPUT_SIZE)
        for image, order in ((bgr, 'BGR'), (rgb, 'RGB')):
            estimator.infer(image, color_order=order)
            got = estimator.model.calls[-1]['input']
            assert got.dtype == want.dtype and got.shape == want.shape and torch.equal(got, want), order
        assert size == (60, 90) and want.shape[2] % 14 == 0 and min(want.shape[2:]) >= 518

    def test_the_output_is_upsampled_bilinear_with_aligned_corners_to_the_input(self, estimator, monkeypatch):
        seen = []
        real = torch.nn.functional.interpolate
        monkeypatch.setattr(torch.nn.functional, 'interpolate', lambda *a, **k: seen.append((a, k)) or real(*a, **k))
        out = estimator.infer(random_rgb(61, 93), color_order='RGB')
        assert len(seen) == 1
        args, kwargs = seen[0]
        assert tuple(args[1]) == (61, 93) and kwargs == {'mode': 'bilinear', 'align_corners': True}
        assert out.shape == (61, 93) and out.dtype == np.float32 and isinstance(out, np.ndarray)

    def test_infer_runs_without_gradients(self, estimator):
        with torch.enable_grad():
            out = estimator.infer(random_rgb(), color_order='RGB')
        assert estimator.model.calls[-1]['grad'] is False and isinstance(out, np.ndarray)

    def test_infer_is_upstreams_infer_image_on_the_stand_in(self, estimator, monkeypatch):
        """infer is upstream's infer_image without its device rule: upstream's own method, run on the stand-in,
        gives the same bits."""
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: False)
        monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: False)
        bgr = np.ascontiguousarray(random_rgb(70, 50)[..., ::-1])
        model = estimator.model
        model.image2tensor = types.MethodType(Upstream.image2tensor, model)
        want = Upstream.infer_image(model, bgr, md.INPUT_SIZE)
        assert np.array_equal(estimator.infer(bgr, color_order='BGR'), want)

    @pytest.mark.parametrize('bad', [np.zeros((8, 8), np.uint8), np.zeros((8, 8, 4), np.uint8),
                                     np.zeros((8, 8, 1), np.uint8), np.zeros((8, 8, 3), np.float32),
                                     np.zeros((8, 8, 3), np.uint16), np.zeros((0, 8, 3), np.uint8),
                                     np.zeros((1, 8, 8, 3), np.uint8), [[[0, 0, 0]]]], ids=lambda a: repr(np.shape(a)))
    def test_refuses_anything_but_h_w_3_uint8(self, estimator, bad):
        with pytest.raises(ValueError, match='uint8'):
            estimator.infer(bad, color_order='RGB')

    def test_depth_at_centre(self, estimator):
        rgb = random_rgb(61, 93)
        depth = estimator.infer(rgb, color_order='RGB')
        got = estimator.depth_at_centre(rgb, color_order='RGB')
        assert got == float(depth[30, 46]) and type(got) is float

    def test_provenance(self, estimator):
        p = estimator.provenance
        assert p['encoder'] == 'vitb' and p['dataset'] == 'vkitti' and p['max_depth_m'] == 80
        assert p['input_size'] == 518 and p['upstream_commit'] == md.UPSTREAM_COMMIT
        assert p['checkpoint_sha256'] == md.CHECKPOINTS['vitb'].sha256
        assert p['checkpoint_revision'] == md.CHECKPOINTS['vitb'].revision
        assert p['torch'] == torch.__version__ and p['cv2'] == cv2.__version__
        assert p['torchvision'] == sys.modules['torchvision'].__version__
        assert p['device'] == 'cpu' and p['xformers'] is False
        import sidewalk_panorama_tools
        assert p['package_version'] == sidewalk_panorama_tools.__version__
        json.dumps(p)                                                    # a run record can store it as it is

    def test_provenance_reports_the_xformers_path_upstream_took(self):
        assert md._vendored().xformers is bool(sys.modules.get('xformers'))


# ---------------------------------------------------------------------------------------------------------------------
# 15. The pixel crop
# ---------------------------------------------------------------------------------------------------------------------

def ramp_view(h=2048, w=2048):
    """Distinct per-channel content, so a channel swap and an interpolation change both show."""
    y, x = np.mgrid[0:h, 0:w]
    return np.stack([(x * 7) % 256, (y * 3) % 256, ((x + y) * 5) % 256], axis=-1).astype(np.uint8)


class TestPixelCrop:

    def test_a_crop_inside_the_view(self):
        view = ramp_view()
        crop, half, clipped = md.centre_crop(view, 300)
        assert crop.shape == (640, 640, 3) and half == 300 and clipped is False
        want = cv2.resize(view[724:1324, 724:1324], (640, 640), interpolation=cv2.INTER_CUBIC)
        assert np.array_equal(crop, want)

    def test_bicubic_not_another_interpolation(self):
        view = ramp_view()
        crop = md.centre_crop(view, 300)[0]
        for other in (cv2.INTER_LINEAR, cv2.INTER_AREA, cv2.INTER_LANCZOS4, cv2.INTER_NEAREST):
            assert not np.array_equal(crop, cv2.resize(view[724:1324, 724:1324], (640, 640), interpolation=other))

    def test_the_channel_order_is_kept(self):
        view = np.zeros((100, 100, 3), np.uint8)
        view[..., 0], view[..., 1], view[..., 2] = 10, 100, 200
        crop = md.centre_crop(view, 20)[0]
        assert np.array_equal(crop[0, 0], [10, 100, 200])

    def test_a_crop_past_the_edge_is_clamped_and_flagged(self):
        view = ramp_view()
        crop, half, clipped = md.centre_crop(view, 1500)
        assert half == 1500 and clipped is True and crop.shape == (640, 640, 3)
        assert np.array_equal(crop, cv2.resize(view, (640, 640), interpolation=cv2.INTER_CUBIC))

    def test_a_non_square_crop_keeps_its_aspect_with_a_640_long_side(self):
        view = ramp_view(1024, 2048)                     # 1600 x 1024 after clipping: int(640 * 1024 / 1600) = 409
        crop, half, clipped = md.centre_crop(view, 800)
        assert crop.shape == (409, 640, 3) and clipped is True
        crop = md.centre_crop(ramp_view(2048, 1024), 800, long_side=100)[0]    # 1024 x 1600: int(100 * 1024 / 1600)
        assert crop.shape == (100, 64, 3)

    def test_a_grey_view(self):
        crop = md.centre_crop(ramp_view()[..., 0], 300)[0]
        assert crop.shape == (640, 640)

    def test_depth_sized_crop(self):
        view = ramp_view()
        crop, half, clipped = md.depth_sized_crop(view, np.float32(10.0))
        assert half == 610 and clipped is False
        assert np.array_equal(crop, md.centre_crop(view, 610)[0])
        assert md.depth_sized_crop(view, 10.0, constant=3000)[1] == 300
        small = md.depth_sized_crop(view, 10.0, long_side=320)[0]
        assert small.shape == (320, 320, 3)
        assert np.array_equal(small, md.centre_crop(view, 610, long_side=320)[0])
        with pytest.raises(ValueError):
            md.depth_sized_crop(view, 0.0)

    @pytest.mark.parametrize('bad', [np.zeros(5, np.uint8), np.zeros((4, 4, 3, 1), np.uint8), 'view'], ids=repr)
    def test_refuses_what_is_not_an_image(self, bad):
        with pytest.raises(ValueError, match='view_img must be'):      # the check, not a later unpacking error
            md.centre_crop(bad, 1)


# ---------------------------------------------------------------------------------------------------------------------
# 16. The real architecture, seeded random weights, against upstream's own infer_image
# ---------------------------------------------------------------------------------------------------------------------

@pytest.fixture(scope='module')
def seeded_vits(tmp_path_factory):
    torch.manual_seed(20261208)
    model = md._vendored().DepthAnythingV2(**md.MODEL_CONFIGS['vits'], max_depth=md.MAX_DEPTH_M).eval()
    path = tmp_path_factory.mktemp('seeded-vits') / 'vits.pth'
    torch.save(model.state_dict(), str(path))
    return model, path


@pytest.mark.parametrize('shape', [(300, 300), (200, 330)], ids=str)
def test_the_wrapper_equals_upstreams_infer_image_bit_for_bit(seeded_vits, monkeypatch, shape):
    model, path = seeded_vits
    data = path.read_bytes()
    pins = dict(md.CHECKPOINTS)
    pins['vits'] = md.Checkpoint('test/seeded', 'vits.pth', '0' * 40, hashlib.sha256(data).hexdigest(), len(data))
    monkeypatch.setattr(md, 'CHECKPOINTS', types.MappingProxyType(pins))
    est = md.DepthEstimator('vits', checkpoint=path, device='cpu')
    rgb = random_rgb(*shape, seed=7)
    bgr = np.ascontiguousarray(rgb[..., ::-1])
    monkeypatch.setattr(torch.cuda, 'is_available', lambda: False)          # keep upstream's own rule on the CPU
    monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: False)
    want = model.infer_image(bgr, md.INPUT_SIZE)
    assert np.array_equal(est.infer(bgr, color_order='BGR'), want)
    assert np.array_equal(est.infer(rgb, color_order='RGB'), want)
    assert est.depth_at_centre(rgb, color_order='RGB') == float(want[shape[0] // 2, shape[1] // 2])


# ---------------------------------------------------------------------------------------------------------------------
# 17. The real checkpoint (opt-in)
# ---------------------------------------------------------------------------------------------------------------------

LIVE = pytest.mark.skipif(not os.environ.get('SIDEWALK_LIVE_DEPTH_TESTS'),
                          reason='set SIDEWALK_LIVE_DEPTH_TESTS=1 (and SIDEWALK_DEPTH_CHECKPOINT=<file>, or a warm '
                                 'Hugging Face cache) to run the real vitb checkpoint')


def load_capture_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location('mono_depth_capture', os.path.join(FIXTURES, 'capture.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@LIVE
def test_the_real_checkpoint_reproduces_the_golden_depths():
    capture = load_capture_module()
    with open(os.path.join(FIXTURES, 'golden_depths.json'), encoding='utf-8') as f:
        golden = json.load(f)
    checkpoint = os.environ.get('SIDEWALK_DEPTH_CHECKPOINT') or md.fetch_checkpoint()
    est = md.DepthEstimator(checkpoint=checkpoint, device='cpu')
    rows = capture.measure(est, names=[g['name'] for g in golden['views']], compare_upstream=True)
    tolerance = golden['tolerance_m']
    assert [r['name'] for r in rows] == [g['name'] for g in golden['views']]
    for row, want in zip(rows, golden['views']):
        assert row['bitwise_equal_to_infer_image'] is True, row['name']
        assert row['rgb_equals_bgr'] is True, row['name']
        assert abs(row['centre_depth_m'] - want['centre_depth_m']) <= tolerance, (row, want)
        assert row['crop_half_px'] == want['crop_half_px'], (row, want)


class Probe:
    """An estimator on ``device`` whose upstream ``infer_image`` records which devices upstream's own rule could see.
    ``upstream_shift`` and ``rgb_shift`` make upstream's answer, or the answer for RGB input, differ by that much."""

    def __init__(self, device, upstream_shift=0.0, rgb_shift=0.0, upstream_raises=False):
        self.device = torch.device(device)
        self.provenance = {'input_size': md.INPUT_SIZE}
        self.seen = []
        self.shifts = upstream_shift, rgb_shift
        self.upstream_raises = upstream_raises
        self.model = types.SimpleNamespace(infer_image=self._infer_image)

    def infer(self, image, *, color_order):
        return np.full(image.shape[:2], 10.0 + (self.shifts[1] if color_order == 'RGB' else 0.0), np.float32)

    def _infer_image(self, image, input_size):
        self.seen.append((torch.cuda.is_available(), torch.backends.mps.is_available()))
        if self.upstream_raises:
            raise RuntimeError('upstream failed')
        return np.full(image.shape[:2], 10.0 + self.shifts[0], np.float32)


class TestTheCaptureComparesUpstreamOnTheEstimatorsDevice:
    """capture.measure's comparison with upstream's ``infer_image``, which picks cuda, else mps, else cpu by itself
    (review 1 of PR 265: it refused outright on any machine with a GPU, so test 17 could not run there)."""

    @pytest.mark.parametrize('device, want', [('cpu', (False, False)), ('cuda', (True, False)), ('mps', (False, True))])
    def test_upstreams_rule_sees_only_the_estimators_device(self, monkeypatch, device, want):
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: True)
        monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: True)
        probe = Probe(device)
        rows = load_capture_module().measure(probe, names=['crosswalk-left'], compare_upstream=True)
        assert probe.seen == [want]
        assert rows[0]['bitwise_equal_to_infer_image'] is True
        assert torch.cuda.is_available() is True and torch.backends.mps.is_available() is True    # restored

    def test_a_device_upstreams_rule_cannot_pick_is_refused(self):
        with pytest.raises(SystemExit, match='meta'):
            load_capture_module().measure(Probe('meta'), names=['crosswalk-left'], compare_upstream=True)

    @pytest.mark.parametrize('cuda', [False, True], ids=['no-cuda', 'cuda-0-current'])
    def test_a_cuda_device_other_than_the_current_one_is_refused(self, monkeypatch, cuda):
        """Upstream sends its input to plain 'cuda', the current device; a model on cuda:1 would get it on cuda:0.
        On a torch without CUDA, an indexed device is refused the same way, not by an AssertionError from torch."""
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: cuda)
        if cuda:        # without CUDA, torch's own current_device() raises AssertionError: it must not be reached
            monkeypatch.setattr(torch.cuda, 'current_device', lambda: 0)
        capture = load_capture_module()
        with pytest.raises(SystemExit, match='cuda:1'):
            capture.measure(Probe('cuda:1'), names=['crosswalk-left'], compare_upstream=True)
        if cuda:
            probe = Probe('cuda:0')
            capture.measure(probe, names=['crosswalk-left'], compare_upstream=True)
            assert probe.seen == [(True, False)]

    def test_availability_is_restored_when_upstream_raises(self, monkeypatch):
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: True)
        monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: True)
        with pytest.raises(RuntimeError, match='upstream failed'):
            load_capture_module().measure(Probe('cpu', upstream_raises=True), names=['crosswalk-left'],
                                          compare_upstream=True)
        assert torch.cuda.is_available() is True and torch.backends.mps.is_available() is True

    @pytest.mark.parametrize('upstream_shift, rgb_shift, want', [(1e-6, 0.0, (False, True)), (0.0, 1e-6, (True, False)),
                                                                 (0.0, 0.0, (True, True))])
    def test_each_parity_flag_is_false_when_its_two_answers_differ(self, upstream_shift, rgb_shift, want):
        """Test 17 and every committed capture rest on these two flags (review 2 of PR 265: both could be hard-coded
        true with every test green)."""
        probe = Probe('cpu', upstream_shift=upstream_shift, rgb_shift=rgb_shift)
        (row,) = load_capture_module().measure(probe, names=['crosswalk-left'], compare_upstream=True)
        assert (row['bitwise_equal_to_infer_image'], row['rgb_equals_bgr']) == want


class TestTheCaptureScript:
    """capture.py's own code paths that only a GPU run reaches: the --device option and the GPU provenance."""

    def rows(self):
        return [{'name': 'crosswalk-left', 'x_norm': 0.06, 'y_norm': 0.62, 'centre_depth_m': 17.6532,
                 'crop_half_px': 345, 'quotient': 6100 / 17.6532, 'bitwise_equal_to_infer_image': True,
                 'rgb_equals_bgr': True}]

    def test_the_device_option_reaches_the_estimator(self, tmp_path, monkeypatch):
        capture = load_capture_module()
        built = []

        def estimator(checkpoint, device):
            built.append(device)
            probe = Probe(device)
            probe.provenance = {'device': str(probe.device)}
            return probe

        monkeypatch.setattr(md, 'DepthEstimator', estimator)
        monkeypatch.setattr(capture, 'measure', lambda est, compare_upstream: self.rows())
        out = tmp_path / 'capture.json'
        capture.main(['--checkpoint', 'unused.pth', '--tolerance', '0.005', '--device', 'mps', '--out', str(out)])
        assert built == ['mps']
        assert json.loads(out.read_text(encoding='utf-8'))['provenance']['device'] == 'mps'

    def test_a_device_upstream_cannot_use_is_refused_before_any_checkpoint_work(self, tmp_path, monkeypatch):
        capture = load_capture_module()
        touched = []
        monkeypatch.setattr(md, 'DepthEstimator', lambda **k: touched.append('load'))
        monkeypatch.setattr(md, 'fetch_checkpoint', lambda *a, **k: touched.append('fetch'))
        with pytest.raises(SystemExit, match='meta'):
            capture.main(['--tolerance', '0.005', '--device', 'meta', '--out', str(tmp_path / 'x.json')])
        assert touched == []

    def test_gpu_provenance_records_the_card_and_each_switch_under_its_own_name(self, monkeypatch):
        capture = load_capture_module()
        fake = types.SimpleNamespace(
            cuda=types.SimpleNamespace(get_device_name=lambda d: 'card for %s' % d,
                                       get_device_capability=lambda d: (8, 6)),
            version=types.SimpleNamespace(cuda='13.0'),
            backends=types.SimpleNamespace(
                cudnn=types.SimpleNamespace(version=lambda: 92000, allow_tf32=True, benchmark=False,
                                            deterministic=False),
                cuda=types.SimpleNamespace(matmul=types.SimpleNamespace(allow_tf32=False))),
            get_float32_matmul_precision=lambda: 'highest')
        calls = []
        monkeypatch.setattr(capture.subprocess, 'run', lambda cmd, **k: calls.append(cmd) or types.SimpleNamespace(
            stdout='580.196.11\n580.196.11\n'))
        got = capture.gpu_provenance(fake, torch.device('cuda', 1))
        assert got == {'gpu': 'card for cuda:1', 'gpu_capability': [8, 6], 'cuda': '13.0', 'cudnn': 92000,
                       'driver': '580.196.11', 'cudnn_allow_tf32': True, 'matmul_allow_tf32': False,
                       'float32_matmul_precision': 'highest', 'cudnn_benchmark': False, 'cudnn_deterministic': False}
        assert not any('-i' in cmd for cmd in calls)       # one driver per host: no device index to mistranslate
        assert capture.gpu_provenance(fake, torch.device('cpu')) == {}
        assert capture.gpu_provenance(fake, torch.device('mps')) == {}
