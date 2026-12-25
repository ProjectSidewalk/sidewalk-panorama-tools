"""sidewalk_panorama_tools.image_tilt's GeoCalib wrapper: needs torch, never GeoCalib (#270 PR A, tests 11-14).

Both CI jobs install CPU torch and fail an import step if it cannot import, so the skip below never hides a broken
install. GeoCalib is never imported here: every test installs a stub ``geocalib`` module in ``sys.modules``, whose
``GeoCalib`` records what it was built with and what ``calibrate`` was handed, and returns what the test says. The
real package's interface is pinned by tests/test_geocalib_contract.py (weekly job), and the real model against the
study by the opt-in test in tests/test_image_tilt.py.
"""

import hashlib
import os
import math
import sys
import types

import numpy as np
import pytest

torch = pytest.importorskip('torch')

from sidewalk_panorama_tools import image_tilt as it  # noqa: E402


class StubGeoCalib(torch.nn.Module):
    """Upstream's GeoCalib(weights=...) interface: records its weights path and every calibrate call; returns
    ``StubGeoCalib.reply`` (vec3d (B, 3), roll and pitch uncertainty (B,)) as float32 tensors."""

    built = []
    reply = None

    def __init__(self, weights='pinhole'):
        super().__init__()
        self.weights = weights
        self.p = torch.nn.Parameter(torch.zeros(1))
        self.calls = []
        StubGeoCalib.built.append(self)

    def calibrate(self, img, camera_model='pinhole', priors=None, shared_intrinsics=False, camera_R_rig=None):
        self.calls.append({'img': img.detach().clone(), 'priors': priors, 'grad': torch.is_grad_enabled(),
                           'device': img.device})
        up, sr, sp = StubGeoCalib.reply or ([[0.0, -1.0, 0.0]] * img.shape[0], [0.01] * img.shape[0],
                                            [0.01] * img.shape[0])
        return {'gravity': types.SimpleNamespace(vec3d=torch.tensor(up, dtype=torch.float32)),
                'roll_uncertainty': torch.tensor(sr, dtype=torch.float32),
                'pitch_uncertainty': torch.tensor(sp, dtype=torch.float32)}


@pytest.fixture
def stub(monkeypatch):
    StubGeoCalib.built.clear()
    StubGeoCalib.reply = None
    module = types.ModuleType('geocalib')
    module.GeoCalib = StubGeoCalib
    monkeypatch.setitem(sys.modules, 'geocalib', module)
    monkeypatch.setattr(it, '_geocalib_install_record', lambda: None)
    return StubGeoCalib


def pin_file(tmp_path, monkeypatch, data=b'stand-in weights', name='pinhole.tar'):
    """Write ``data`` and make it the pinned checkpoint (size and sha256)."""
    path = tmp_path / name
    path.write_bytes(data)
    monkeypatch.setattr(it, 'WEIGHTS_SIZE', len(data))
    monkeypatch.setattr(it, 'WEIGHTS_SHA256', hashlib.sha256(data).hexdigest())
    return path


@pytest.fixture
def estimator(tmp_path, monkeypatch, stub):
    return it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')


def views(seed=0):
    return np.random.default_rng(seed).integers(0, 256, (4, 512, 512, 3), dtype=np.uint8)


# ---------------------------------------------------------------------------------------------------------------------
# 11. What the model receives
# ---------------------------------------------------------------------------------------------------------------------

class TestWhatTheModelSees:

    def test_a_float_batch_in_0_1_nchw_rgb(self, estimator):
        v = views()
        estimator.calibrate(v)
        call = estimator.model.calls[-1]
        img = call['img']
        assert img.dtype == torch.float32 and tuple(img.shape) == (4, 3, 512, 512)
        assert float(img.min()) >= 0.0 and float(img.max()) <= 1.0
        # channel 0 is R, channel 2 is B: RGB in, RGB to the model (BGR would put v[..., 2] first)
        assert torch.equal(img, torch.from_numpy(v).permute(0, 3, 1, 2).float().div(255.0))

    def test_no_gradients_on_the_models_device_and_the_focal_prior(self, estimator):
        estimator.calibrate(views())
        call = estimator.model.calls[-1]
        assert call['grad'] is False
        assert call['device'] == next(estimator.model.parameters()).device == torch.device('cpu')
        focal = call['priors']['focal']
        assert set(call['priors']) == {'focal'}
        assert torch.equal(focal, torch.full((4,), 256.0)) and focal.device == call['device']
        assert it.FOCAL_PX == pytest.approx(256.0, abs=1e-9)

    def test_the_batch_and_the_focal_prior_go_to_the_models_device(self, tmp_path, monkeypatch, stub):
        # On a CPU-only runner the default device is cpu, where a tensor left on the CPU looks right; the meta device
        # makes a batch or a focal prior that was never moved visible (review 1 of PR 271, S5).
        est = it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='meta')
        est.calibrate(views())
        call = est.model.calls[-1]
        assert call['device'] == torch.device('meta')
        assert call['priors']['focal'].device == torch.device('meta')

    def test_the_model_is_in_eval_mode(self, estimator):
        assert not estimator.model.training

    def test_the_outputs_come_back_as_given(self, estimator, stub):
        stub.reply = ([[0.1, -0.9, 0.2], [0.0, -1.0, 0.0], [-0.3, -0.8, 0.1], [0.2, -0.7, -0.4]],
                      [0.01, 0.02, 0.03, 0.04], [0.05, 0.06, 0.07, 0.08])
        g, sr, sp = estimator.calibrate(views())
        assert np.allclose(g, np.float32(stub.reply[0]), atol=0) and g.shape == (4, 3)
        assert np.array_equal(sr, np.float32(stub.reply[1]).astype(float))
        assert np.array_equal(sp, np.float32(stub.reply[2]).astype(float))

    @pytest.mark.parametrize('bad', [np.zeros((3, 512, 512, 3), np.uint8), np.zeros((4, 512, 512, 3), np.float32),
                                     np.zeros((4, 256, 256, 3), np.uint8)])
    def test_refuses_anything_but_four_512_rgb_uint8_views(self, estimator, bad):
        with pytest.raises(ValueError):
            estimator.calibrate(bad)

    def test_an_explicit_device_is_used(self, tmp_path, monkeypatch, stub):
        est = it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='meta')
        assert est.device == torch.device('meta') and est.model_record['device'] == 'meta'
        assert next(est.model.parameters()).device == torch.device('meta')

    @pytest.mark.parametrize('cuda, want', [(True, 'cuda'), (False, 'cpu')])
    def test_no_device_is_the_studys_rule(self, tmp_path, monkeypatch, stub, cuda, want):
        monkeypatch.setattr(torch.cuda, 'is_available', lambda: cuda)
        monkeypatch.setattr(StubGeoCalib, 'to', lambda self, device: self)     # no real cuda here
        est = it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch))
        assert est.device == torch.device(want)


# ---------------------------------------------------------------------------------------------------------------------
# 12. GeoCalib's camera frame to RFU, through the wrapper
# ---------------------------------------------------------------------------------------------------------------------

class TestCameraFrame:

    @pytest.mark.parametrize('lean, offset', [('right', 90.0), ('forward', 0.0)])
    def test_each_views_lean_lands_at_the_right_bearing(self, estimator, stub, lean, offset):
        a = math.radians(10.0)
        cam = [math.sin(a), -math.cos(a), 0.0] if lean == 'right' else [0.0, -math.cos(a), math.sin(a)]
        stub.reply = ([cam] * 4, [0.01] * 4, [0.01] * 4)
        g, _, _ = estimator.calibrate(views())
        for k, yaw in enumerate(it.VIEW_YAWS):
            t, d = it.tilt_and_direction(it.camera_up_to_rfu(g[k], yaw))
            assert t == pytest.approx(10.0, abs=1e-5)
            assert it.pano_pose.wrap_deg(d - (yaw + offset)) == pytest.approx(0.0, abs=1e-5)

    def test_a_level_model_gives_a_level_estimate(self, estimator, monkeypatch):
        monkeypatch.setattr(it, 'render_views', lambda pano, frame: views())
        est = estimator.estimate(np.full((8, 2048, 3), 100, np.uint8))
        assert est.tilt_deg == pytest.approx(0.0, abs=1e-5) and est.views_used == 4
        assert len(estimator.model.calls) == 10
        assert est.model == estimator.model_record and est.model is not estimator.model_record


# ---------------------------------------------------------------------------------------------------------------------
# 13. The checkpoint and torch
# ---------------------------------------------------------------------------------------------------------------------

class TestCheckpoint:

    def test_the_wrong_size_is_refused_before_any_load(self, tmp_path, monkeypatch, stub):
        path = pin_file(tmp_path, monkeypatch)
        monkeypatch.setattr(it, 'WEIGHTS_SIZE', it.WEIGHTS_SIZE + 1)
        monkeypatch.setattr(it, '_sha256', lambda p: pytest.fail('hashed a file of the wrong size'))
        with pytest.raises(it.CheckpointMismatchError, match='bytes'):
            it.TiltEstimator(checkpoint=path, device='cpu')
        assert stub.built == []

    def test_the_wrong_hash_is_refused_before_any_load(self, tmp_path, monkeypatch, stub):
        path = pin_file(tmp_path, monkeypatch)
        path.write_bytes(b'stand-in weightz')                   # same size, other bytes
        with pytest.raises(it.CheckpointMismatchError, match='sha256'):
            it.TiltEstimator(checkpoint=path, device='cpu')
        assert stub.built == []

    def test_the_mismatch_is_a_value_error(self):
        assert issubclass(it.CheckpointMismatchError, ValueError)

    def test_the_verified_path_is_what_geocalib_loads(self, tmp_path, monkeypatch, stub):
        path = pin_file(tmp_path, monkeypatch)
        est = it.TiltEstimator(checkpoint=path, device='cpu')
        assert stub.built[0].weights == str(path) and stub.built[0].weights not in ('pinhole', 'distorted')
        assert est.model_record['weights_sha256'] == it.WEIGHTS_SHA256

    def test_a_given_checkpoint_downloads_nothing(self, tmp_path, monkeypatch, stub):
        monkeypatch.setattr(torch.hub, 'download_url_to_file', lambda *a, **k: pytest.fail('downloaded'))
        monkeypatch.setattr(it, 'fetch_checkpoint', lambda **k: pytest.fail('fetched'))
        it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')

    def test_a_given_checkpoint_with_a_cache_dir_is_refused(self, tmp_path, monkeypatch, stub):
        with pytest.raises(ValueError, match='cache_dir'):
            it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), cache_dir=str(tmp_path), device='cpu')

    def test_no_checkpoint_fetches_once_into_the_cache_and_hashes_it(self, tmp_path, monkeypatch, stub):
        data = b'stand-in weights'
        pin_file(tmp_path, monkeypatch, data, name='elsewhere')
        calls = []

        def download(url, dst, *args, **kwargs):
            calls.append((url, dst))
            with open(dst, 'wb') as f:
                f.write(data)

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        cache = tmp_path / 'cache'
        est = it.TiltEstimator(cache_dir=str(cache), device='cpu')
        assert len(calls) == 1 and calls[0][0] == it.WEIGHTS_URL       # to a temporary name, then renamed (below)
        assert stub.built[-1].weights == str(cache / 'pinhole.tar')
        it.TiltEstimator(cache_dir=str(cache), device='cpu')            # cached: no second download
        assert len(calls) == 1 and est is not None

    def test_the_default_cache_is_upstreams_own(self, tmp_path, monkeypatch, stub):
        monkeypatch.setattr(torch.hub, 'get_dir', lambda: str(tmp_path / 'hub'))
        data = b'stand-in weights'
        pin_file(tmp_path, monkeypatch, data, name='elsewhere')
        (tmp_path / 'hub' / 'geocalib').mkdir(parents=True)
        (tmp_path / 'hub' / 'geocalib' / 'pinhole.tar').write_bytes(data)
        monkeypatch.setattr(torch.hub, 'download_url_to_file', lambda *a, **k: pytest.fail('downloaded'))
        assert it.fetch_checkpoint() == str(tmp_path / 'hub' / 'geocalib' / 'pinhole.tar')

    def test_the_download_lands_under_a_temporary_name_then_moves_into_place(self, tmp_path, monkeypatch, stub):
        data = b'stand-in weights'
        pin_file(tmp_path, monkeypatch, data, name='elsewhere')
        seen = []

        def download(url, dst, *args, **kwargs):
            seen.append(dst)
            with open(dst, 'wb') as f:
                f.write(data)

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        cache = tmp_path / 'cache'
        assert it.fetch_checkpoint(cache_dir=str(cache)) == str(cache / 'pinhole.tar')
        assert len(seen) == 1 and seen[0] != str(cache / 'pinhole.tar')
        assert os.path.dirname(seen[0]) == str(cache)                    # same directory: the move is a rename
        assert sorted(os.listdir(cache)) == ['pinhole.tar']

    def test_a_bad_download_is_not_left_in_the_cache(self, tmp_path, monkeypatch, stub):
        # Review 1 of PR 271, S3: a download that is not the pin used to stay at the cache path (upstream's own, by
        # default), so every later call failed the same way and upstream's unverified loader would read it.
        pin_file(tmp_path, monkeypatch, name='elsewhere')
        calls = []

        def download(url, dst, *args, **kwargs):
            calls.append(dst)
            with open(dst, 'wb') as f:
                f.write(b'<html>rate limited</html>')

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        cache = tmp_path / 'cache'
        for attempt in (1, 2):
            with pytest.raises(it.CheckpointMismatchError, match='download'):
                it.fetch_checkpoint(cache_dir=str(cache))
            assert os.listdir(cache) == [] and len(calls) == attempt     # nothing kept; the next call tries again
        assert stub.built == []

    def test_an_interrupted_download_leaves_nothing(self, tmp_path, monkeypatch, stub):
        pin_file(tmp_path, monkeypatch, name='elsewhere')

        def download(url, dst, *args, **kwargs):
            with open(dst, 'wb') as f:
                f.write(b'half a file')
            raise OSError('connection reset')

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        cache = tmp_path / 'cache'
        with pytest.raises(OSError, match='connection reset'):
            it.fetch_checkpoint(cache_dir=str(cache))
        assert os.listdir(cache) == []

    def test_a_cached_file_that_is_not_the_pin_names_the_remedy(self, tmp_path, monkeypatch, stub):
        pin_file(tmp_path, monkeypatch, name='elsewhere')
        (tmp_path / 'cache').mkdir()
        bad = tmp_path / 'cache' / 'pinhole.tar'
        bad.write_bytes(b'something else entirely')
        monkeypatch.setattr(torch.hub, 'download_url_to_file', lambda *a, **k: pytest.fail('downloaded'))
        with pytest.raises(it.CheckpointMismatchError) as e:
            it.fetch_checkpoint(cache_dir=str(tmp_path / 'cache'))
        assert str(bad) in str(e.value) and 'delete' in str(e.value).lower()
        assert bad.read_bytes() == b'something else entirely'           # reported, never deleted by us

    def test_a_cold_download_is_hashed_once(self, tmp_path, monkeypatch, stub):
        # Review 2 of PR 271, G4: the temporary file is verified before the rename, so hashing the renamed file again
        # re-read 116 MB to learn nothing. TiltEstimator does not hash it again: fetch_checkpoint's check is the one.
        data = b'stand-in weights'
        pin_file(tmp_path, monkeypatch, data, name='elsewhere')
        hashed, real = [], it._sha256
        monkeypatch.setattr(it, '_sha256', lambda p: hashed.append(p) or real(p))

        def download(url, dst, *args, **kwargs):
            with open(dst, 'wb') as f:
                f.write(data)

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        cache = tmp_path / 'cache'
        assert it.fetch_checkpoint(cache_dir=str(cache)) == str(cache / 'pinhole.tar')
        assert len(hashed) == 1 and hashed[0] != str(cache / 'pinhole.tar')

    def test_losing_the_rename_to_another_process_uses_its_file(self, tmp_path, monkeypatch, stub):
        # Review 2 of PR 271, G3: two processes on a cold cache both download; on Windows the second rename fails
        # (PermissionError) while the first process holds the file open. The file in place is then checked and used.
        data = b'stand-in weights'
        pin_file(tmp_path, monkeypatch, data, name='elsewhere')
        cache = tmp_path / 'cache'

        def download(url, dst, *args, **kwargs):
            with open(dst, 'wb') as f:
                f.write(data)

        def replace(src, dst):
            with open(dst, 'wb') as f:                                  # the other process got there first
                f.write(data)
            raise PermissionError(5, 'Access is denied', dst)

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        monkeypatch.setattr(os, 'replace', replace)
        assert it.fetch_checkpoint(cache_dir=str(cache)) == str(cache / 'pinhole.tar')
        assert sorted(os.listdir(cache)) == ['pinhole.tar']

    def test_a_failed_rename_with_nothing_in_place_still_raises(self, tmp_path, monkeypatch, stub):
        pin_file(tmp_path, monkeypatch, name='elsewhere')

        def download(url, dst, *args, **kwargs):
            with open(dst, 'wb') as f:
                f.write(b'stand-in weights')

        def replace(src, dst):
            raise PermissionError(5, 'Access is denied', dst)

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        monkeypatch.setattr(os, 'replace', replace)
        cache = tmp_path / 'cache'
        with pytest.raises(PermissionError):
            it.fetch_checkpoint(cache_dir=str(cache))
        assert os.listdir(cache) == []

    def test_a_lost_rename_to_a_file_that_is_not_the_pin_names_the_remedy(self, tmp_path, monkeypatch, stub):
        pin_file(tmp_path, monkeypatch, name='elsewhere')

        def download(url, dst, *args, **kwargs):
            with open(dst, 'wb') as f:
                f.write(b'stand-in weights')

        def replace(src, dst):
            with open(dst, 'wb') as f:
                f.write(b'something else entirely')
            raise PermissionError(5, 'Access is denied', dst)

        monkeypatch.setattr(torch.hub, 'download_url_to_file', download)
        monkeypatch.setattr(os, 'replace', replace)
        cache = tmp_path / 'cache'
        with pytest.raises(it.CheckpointMismatchError, match='Delete'):
            it.fetch_checkpoint(cache_dir=str(cache))
        assert sorted(os.listdir(cache)) == ['pinhole.tar']

    def test_a_cached_file_that_is_not_the_pin_is_refused(self, tmp_path, monkeypatch, stub):
        pin_file(tmp_path, monkeypatch, name='elsewhere')
        (tmp_path / 'cache').mkdir()
        (tmp_path / 'cache' / 'pinhole.tar').write_bytes(b'something else entirely')
        monkeypatch.setattr(torch.hub, 'download_url_to_file', lambda *a, **k: pytest.fail('downloaded'))
        with pytest.raises(it.CheckpointMismatchError):
            it.TiltEstimator(cache_dir=str(tmp_path / 'cache'), device='cpu')
        assert stub.built == []

    @pytest.mark.parametrize('version', ['2.5.1', '2.5.1+cu121', '1.13.0', '2.0.0a0'])
    def test_torch_below_2_6_is_refused(self, tmp_path, monkeypatch, stub, version):
        monkeypatch.setattr(torch, '__version__', version)
        with pytest.raises(ImportError, match='2.6'):
            it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')
        assert stub.built == []

    @pytest.mark.parametrize('version', ['2.6.0', '2.13.0+cpu', '2.14.1+cu126', '3.0.0'])
    def test_torch_2_6_and_later_are_accepted(self, tmp_path, monkeypatch, stub, version):
        monkeypatch.setattr(torch, '__version__', version)
        it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')

    def test_no_geocalib_names_everything_to_install(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, 'geocalib', None)               # import geocalib -> ImportError
        with pytest.raises(ImportError) as e:
            it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')
        msg = str(e.value)
        assert '[tilt]' in msg and it.GEOCALIB_COMMIT in msg and '--no-deps' in msg and 'opencv' in msg.lower()


# ---------------------------------------------------------------------------------------------------------------------
# 14. Which GeoCalib is installed
# ---------------------------------------------------------------------------------------------------------------------

class TestGeoCalibCommit:

    def record(self, commit):
        return {'url': 'https://github.com/cvg/GeoCalib.git', 'vcs_info': {'vcs': 'git', 'commit_id': commit}}

    def test_another_commit_is_refused(self, tmp_path, monkeypatch, stub):
        monkeypatch.setattr(it, '_geocalib_install_record', lambda: self.record('0' * 40))
        with pytest.raises(it.GeoCalibVersionError, match=it.GEOCALIB_COMMIT):
            it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')
        assert stub.built == []

    def test_the_pinned_commit_is_recorded(self, tmp_path, monkeypatch, stub):
        monkeypatch.setattr(it, '_geocalib_install_record', lambda: self.record(it.GEOCALIB_COMMIT))
        est = it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')
        assert est.model_record['geocalib_commit'] == it.GEOCALIB_COMMIT

    @pytest.mark.parametrize('record', [None, {'url': 'file:///src/GeoCalib', 'dir_info': {}}, {}])
    def test_no_record_is_accepted_and_reported_unknown(self, tmp_path, monkeypatch, stub, record):
        monkeypatch.setattr(it, '_geocalib_install_record', lambda: record)
        est = it.TiltEstimator(checkpoint=pin_file(tmp_path, monkeypatch), device='cpu')
        assert est.model_record['geocalib_commit'] == 'unknown'

    def test_the_version_error_is_an_import_error(self):
        assert issubclass(it.GeoCalibVersionError, ImportError)

    def test_the_install_record_is_read_from_the_distribution(self, monkeypatch):
        from importlib import metadata

        class Dist:
            def read_text(self, name):
                assert name == 'direct_url.json'
                return '{"url": "https://github.com/cvg/GeoCalib.git", "vcs_info": {"commit_id": "abc"}}'

        monkeypatch.setattr(metadata, 'distribution', lambda name: Dist() if name == 'geocalib' else None)
        assert it._geocalib_install_record()['vcs_info']['commit_id'] == 'abc'

        def missing(name):
            raise metadata.PackageNotFoundError(name)

        monkeypatch.setattr(metadata, 'distribution', missing)
        assert it._geocalib_install_record() is None

    @pytest.mark.parametrize('text', [None, '', 'not json {'])
    def test_an_empty_or_unreadable_install_record_is_none(self, monkeypatch, text):
        # None (no direct_url.json: an ordinary index install) and a file that does not parse both read as "no
        # record", so the estimator reports the commit as unknown rather than refusing or crashing.
        from importlib import metadata

        class Dist:
            def read_text(self, name):
                return text

        monkeypatch.setattr(metadata, 'distribution', lambda name: Dist())
        assert it._geocalib_install_record() is None

    def test_the_model_record(self, estimator):
        r = estimator.model_record
        assert r['estimator_revision'] == it.ESTIMATOR_REVISION and r['study_commit'] == it.STUDY_COMMIT
        assert r['weights_url'] == it.WEIGHTS_URL and r['torch'] == torch.__version__ and r['device'] == 'cpu'
        from sidewalk_panorama_tools import __version__
        assert r['package_version'] == __version__
