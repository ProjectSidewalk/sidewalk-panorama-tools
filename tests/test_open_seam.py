"""The GSV downloader flags a stitch whose picture does not wrap (#274): the verdict in downloaders/common.py, the
flag after the save, and the `seam-open` run condition. The measurement is TestTheSeamMeasurement in
test_black_bands.py; where the limit comes from is test_seam_calibration_report.py.

What it defends against: 9803 stored files were the top-left corner of a larger pano, whole as JPEGs and exactly
the size asked for, and nothing looked at the picture (reports/2026-12-21-truncated-panos-postmortem.md).
"""

import csv
import logging
import os

import pytest
from PIL import Image

import DownloadRunner
from downloaders import common, gsv
from downloaders.common import DownloadResult

PANO_ID = 'seamPanoAAAAAAAAAAAAAA'
WARNING = 'IMAGEDOWNLOAD: WARNING'


def stitch(step=0, size=(1024, 512)):
    """A grey frame whose last 64 columns are `step` luma brighter than its first: a seam MAE of exactly `step`."""
    image = Image.new('RGB', size, (100, 100, 100))
    image.paste((100 + step,) * 3, (size[0] - 64, 0, size[0], size[1]))
    return image


def pano(pano_id=PANO_ID, size=(1024, 512)):
    return {'pano_id': pano_id, 'source': 'gsv', 'width': size[0], 'height': size[1]}


def stub(monkeypatch, image, upscaled=False):
    monkeypatch.setattr(gsv, 'resolve_frame',
                        lambda info: gsv.ResolvedFrame(image.width, image.height, 5, True, image.size, 'photometa'))
    monkeypatch.setattr(gsv, 'fetch_pano_image', lambda *a: gsv.StitchedPano(image, 0, upscaled))


def pano_file(tmp_path):
    return tmp_path / PANO_ID[:2] / (PANO_ID + '.jpg')


class TestTheVerdict:
    def test_the_limit_is_strict_and_read_at_call_time(self, monkeypatch):
        assert not common.seam_is_open(common.SEAM_OPEN_MAE)
        assert common.seam_is_open(common.SEAM_OPEN_MAE + 0.01)
        assert common.seam_is_open(5.0, limit=4.0)
        monkeypatch.setattr(common, 'SEAM_OPEN_MAE', 1.0)
        assert common.seam_is_open(1.5)

    @pytest.mark.filterwarnings('ignore::PIL.Image.DecompressionBombWarning')
    def test_the_sample_pano_is_closed_and_its_corner_is_open(self):
        """The #274 shape on a real pano: the top-left 26 of 32 tiles each way."""
        common.raise_decompression_bomb_ceiling()
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'samples', 'sample_pano.jpg')
        with Image.open(path) as whole:
            assert not common.seam_is_open(common.seam_mae(whole))
            assert common.seam_is_open(common.seam_mae(whole.crop((0, 0, 10816, 5408))))


class TestTheDownloaderSavesAndFlags:
    def test_an_open_seam_is_saved_flagged_and_changes_no_verdict(self, monkeypatch, tmp_path, capsys, caplog):
        caplog.set_level(logging.WARNING)
        stub(monkeypatch, stitch(60))

        assert gsv.download_single_pano(str(tmp_path), pano()) == DownloadResult.success

        assert pano_file(tmp_path).is_file()
        out = capsys.readouterr().out
        logged = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert out.count(WARNING) == 1 and len(logged) == 1
        for text in (out, logged[0]):
            assert PANO_ID in text and 'open seam' in text and 'frame disagreement' not in text
        assert gsv._open_seam_run.details == [
            'pano %s: saved with an open seam, MAE 60.0 (limit %.1f)' % (PANO_ID, common.SEAM_OPEN_MAE)]
        assert gsv._open_seam_run.saved == 1 and gsv._edge_band_run.saved == 0

    def test_an_upscaled_stitch_keeps_fallback_success(self, monkeypatch, tmp_path):
        stub(monkeypatch, stitch(60), upscaled=True)
        assert gsv.download_single_pano(str(tmp_path), pano()) == DownloadResult.fallback_success
        assert gsv._open_seam_run.saved == 1

    def test_a_seam_at_the_limit_is_silent(self, monkeypatch, tmp_path, capsys):
        stub(monkeypatch, stitch(int(common.SEAM_OPEN_MAE)))
        assert gsv.download_single_pano(str(tmp_path), pano()) == DownloadResult.success
        assert WARNING not in capsys.readouterr().out and gsv._open_seam_run.saved == 0

    def test_the_flag_fires_after_the_save(self, monkeypatch, tmp_path):
        """The archive rule: whatever the flag does, the pano is already on disk."""
        def crash(image, pano_id):
            assert pano_file(tmp_path).is_file(), 'flagged before the save'
            raise RuntimeError('flag crashed')
        monkeypatch.setattr(gsv, '_flag_open_seam', crash)
        stub(monkeypatch, stitch(60))
        with pytest.raises(RuntimeError, match='flag crashed'):
            gsv.download_single_pano(str(tmp_path), pano())
        assert pano_file(tmp_path).is_file()

    def test_a_frame_too_small_to_have_a_seam_is_saved_silently(self, monkeypatch, tmp_path):
        stub(monkeypatch, Image.new('RGB', (8, 4)))
        assert gsv.download_single_pano(str(tmp_path), pano(size=(8, 4))) == DownloadResult.success
        assert gsv._open_seam_run.saved == 0


class TestTheCondition:
    def run_phase(self, monkeypatch, tmp_path, image, ids=(PANO_ID,)):
        tmp_path.mkdir(exist_ok=True)
        stub(monkeypatch, image)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        summary = {'image_stop': None, 'depth_stop': None}
        DownloadRunner.download_panorama_images(str(tmp_path), [pano(i) for i in ids], stop_reasons=summary)
        return summary.get('conditions', [])

    def test_two_open_seams_are_ledgered_and_one_condition_naming_the_first(self, monkeypatch, tmp_path, capsys,
                                                                            caplog):
        caplog.set_level(logging.WARNING)
        ids = ('firstPanoAAAAAAAAAAAAA', 'secondPanoAAAAAAAAAAAA')

        condition, = self.run_phase(monkeypatch, tmp_path, stitch(60), ids)

        assert condition['code'] == DownloadRunner.CONDITION_OPEN_SEAM == 'seam-open'
        assert condition['detail'] == ('2 pano(s) saved with an open seam; first: pano %s: saved with an open seam, '
                                       'MAE 60.0 (limit %.1f)' % (ids[0], common.SEAM_OPEN_MAE))
        with open(str(tmp_path / 'pano_id_log.csv'), newline='') as f:
            assert {r[0]: r[1] for r in csv.reader(f) if r and r[0] in ids} == {ids[0]: '1', ids[1]: '1'}
        assert capsys.readouterr().out.count('seam-open condition') == 1
        assert sum('seam-open condition' in r.getMessage() for r in caplog.records) == 1

    def test_a_closed_seam_notes_nothing(self, monkeypatch, tmp_path, capsys):
        assert self.run_phase(monkeypatch, tmp_path, stitch(0)) == []
        assert 'seam-open' not in capsys.readouterr().out

    def test_a_second_phase_reports_only_its_own(self, monkeypatch, tmp_path):
        self.run_phase(monkeypatch, tmp_path / 'one', stitch(60), ('firstPanoAAAAAAAAAAAAA',))
        second, = self.run_phase(monkeypatch, tmp_path / 'two', stitch(60), ('secondPanoAAAAAAAAAAAA',))
        assert second['detail'].startswith('1 pano(s)') and 'secondPano' in second['detail']
        assert self.run_phase(monkeypatch, tmp_path / 'three', stitch(0), ('thirdPanoAAAAAAAAAAAAA',)) == []

    def test_a_missing_right_side_is_both_conditions(self, monkeypatch, tmp_path):
        """Black tiles down the right edge are a deep band AND an open seam; each names its own remedy."""
        image = stitch(0)
        image.paste((0, 0, 0), (832, 0, 1024, 512))
        codes = [c['code'] for c in self.run_phase(monkeypatch, tmp_path, image)]
        assert codes == [DownloadRunner.CONDITION_EDGE_BAND, DownloadRunner.CONDITION_OPEN_SEAM]

    def test_run_resets_the_memory(self, monkeypatch):
        gsv._open_seam_run.saved = 7
        gsv._open_seam_run.details.append('pano x')
        monkeypatch.setattr(DownloadRunner, '_run_phases', lambda *a, **k: None)
        DownloadRunner.run('sidewalk-test.invalid', '/nowhere', skip_depth=True)
        assert gsv._open_seam_run.saved == 0 and gsv._open_seam_run.details == []
