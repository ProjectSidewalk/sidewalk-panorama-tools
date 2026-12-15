"""J5 (#270 PR A): the image_tilt port's re-score of the study's 100 cards, ``reports/scripts/image_tilt_j5_rescore.py``.

Synthetic tests of the scoring and the card checks, then the committed run: the summary is recomputed from the
committed inputs and must equal the committed summary, and the numbers ``report_numbers`` lists, and the run time, must be
in the report (not every number its J5 section quotes). The ``repeat`` step (the study's own code run once more,
2026-12-15) gets the same treatment: synthetic tests, its committed summary recomputed, and the numbers
``repeat_report_numbers`` lists found in the report.
"""

import base64
import csv
import hashlib
import io
import json
import os
import sys

import numpy as np
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO_ROOT, 'reports', 'scripts')
for p in (REPO_ROOT, SCRIPTS):
    if p not in sys.path:
        sys.path.insert(0, p)

import image_tilt_j5_rescore as j5  # noqa: E402

DATA = os.path.join(REPO_ROOT, 'reports', 'data', '2026-12-13-image-tilt-j5')
REPORT = os.path.join(REPO_ROOT, 'reports', '2026-12-12-image-tilt-port-parity.md')


def est(t, d=0.0):
    return {'tilt_deg': t, 'direction_deg': d}


def sealed(t, d=0.0):
    return {'tilt_deg': t, 'direction': d}


class TestScore:

    def test_the_counts_follow_the_verdicts(self):
        port = {'a': est(20), 'b': est(3), 'c': est(9), 'd': est(2), 'e': est(30)}
        study = {k: sealed(v['tilt_deg']) for k, v in port.items()}
        s = j5.score(port, study, {'a': 'tilted', 'b': 'tilted', 'c': 'fine', 'd': 'fine', 'e': 'cant_tell'})
        assert (s['port']['tilted_flagged'], s['port']['tilted_n']) == (1, 2)
        assert (s['port']['fine_left'], s['port']['fine_n']) == (1, 2)
        assert (s['port']['cant_tell_flagged'], s['port']['cant_tell_n']) == (1, 1)
        assert s['port'] == s['study'] and s['flips'] == []

    def test_the_threshold_is_strict(self):
        s = j5.score({'a': est(7.73)}, {'a': sealed(7.73)}, {'a': 'tilted'})
        assert s['port']['tilted_flagged'] == 0
        s = j5.score({'a': est(7.7301)}, {'a': sealed(7.73)}, {'a': 'tilted'})
        assert s['port']['tilted_flagged'] == 1 and len(s['flips']) == 1

    def test_a_flip_carries_both_distances_from_the_threshold(self):
        s = j5.score({'a': est(7.9)}, {'a': sealed(7.5)}, {'a': 'fine'})
        (f,) = s['flips']
        assert f['pano_id'] == 'a' and f['verdict'] == 'fine'
        assert f['study_from_threshold_deg'] == pytest.approx(-0.23) and f['port_from_threshold_deg'] == pytest.approx(0.17)
        assert s['port']['fine_left'] == 0 and s['study']['fine_left'] == 1

    def test_a_card_with_no_estimate_is_not_flagged_and_is_listed(self):
        port = {'a': dict(est(None), error='TiltEstimationError: x'), 'b': est(9)}
        s = j5.score(port, {'a': sealed(20), 'b': sealed(9)}, {'a': 'tilted', 'b': 'tilted'})
        assert s['port']['tilted_flagged'] == 1 and s['study']['tilted_flagged'] == 2
        assert [r['pano_id'] for r in s['no_estimate']] == ['a'] and s['diff']['tilt_abs']['n'] == 1
        assert [f['pano_id'] for f in s['flips']] == ['a'] and s['flips'][0]['port_from_threshold_deg'] is None

    def test_the_difference_statistics(self):
        port = {'a': est(1.0), 'b': est(2.5), 'c': est(5.0), 'd': est(10.3)}
        study = {'a': sealed(1.0), 'b': sealed(2.0), 'c': sealed(6.0), 'd': sealed(10.0)}
        s = j5.score(port, study, {})
        d = s['diff']
        assert d['tilt_abs']['n'] == 4 and d['tilt_abs']['max'] == pytest.approx(1.0)
        assert d['tilt_abs']['median'] == pytest.approx(0.4)
        assert d['tilt_signed_mean'] == pytest.approx((0 + 0.5 - 1.0 + 0.3) / 4)
        assert d['over_study_tolerance'] == 3 and d['over_study_repeat'] == 3
        assert [r['pano_id'] for r in d['largest']] == ['c', 'b', 'd', 'a']
        assert s['port']['unrated'] == 4

    def test_the_up_angle_sees_a_change_of_direction(self):
        s = j5.score({'a': est(10.0, 90.0)}, {'a': sealed(10.0, 270.0)}, {})
        assert s['diff']['tilt_abs']['max'] == 0.0
        assert s['diff']['up_angle']['max'] == pytest.approx(20.0, abs=1e-9)
        s = j5.score({'a': est(10.0, -90.0)}, {'a': sealed(10.0, 270.0)}, {})   # the port's (-180, 180]
        assert s['diff']['up_angle']['max'] == pytest.approx(0.0, abs=1e-6)

    def test_the_margins_name_where_a_threshold_could_fall(self):
        port = {'a': est(9.0), 'b': est(20.0), 'c': est(7.8), 'd': est(3.0), 'e': est(50.0)}
        study = {k: sealed(v['tilt_deg'] - 0.1) for k, v in port.items()}
        s = j5.score(port, study, {'a': 'tilted', 'b': 'tilted', 'c': 'fine', 'd': 'fine', 'e': 'cant_tell'})
        assert s['margins']['port'] == {'tilted_min_deg': 9.0, 'fine_largest_deg': [7.8, 3.0]}
        assert s['margins']['study']['tilted_min_deg'] == pytest.approx(8.9)

    def test_different_cards_are_refused(self):
        with pytest.raises(ValueError, match='different cards'):
            j5.score({'a': est(1)}, {'b': sealed(1)}, {})

    def test_the_section_8_match(self):
        tilted = {'t%d' % i: est(20) for i in range(5)}
        fine = {'f%d' % i: est(9 if i < 2 else 3) for i in range(92)}
        port = dict(tilted, **fine)
        verdicts = dict({k: 'tilted' for k in tilted}, **{k: 'fine' for k in fine})
        s = j5.score(port, {k: sealed(v['tilt_deg']) for k, v in port.items()}, verdicts)
        assert s['port_matches_section_8'] and s['study_matches_section_8']
        port['f50'] = est(8)
        s = j5.score(port, {k: sealed(20 if k[0] == 't' else (9 if k in ('f0', 'f1') else 3)) for k in port},
                     verdicts)
        assert not s['port_matches_section_8'] and s['study_matches_section_8']


class TestRepeat:
    """``repeat``: the study's own code run once more, set beside the stored estimates and the port."""

    def test_the_rerun_is_scored_and_the_three_gaps_name_their_pair(self):
        stored = {'a': sealed(7.73), 'b': sealed(20.0), 'c': sealed(1.0)}
        rerun = {'a': est(7.9), 'b': est(20.1), 'c': est(1.5)}
        port = {'a': est(7.7), 'b': est(20.3), 'c': est(1.0)}         # the port leaves a; the re-run flags it
        s = j5.repeat(port, stored, rerun, {'a': 'fine', 'b': 'tilted', 'c': 'fine'})
        assert (s['rerun']['fine_left'], s['rerun']['fine_n'], s['rerun']['tilted_flagged']) == (1, 2, 1)
        assert s['rerun_matches_section_8'] is False
        g = s['gaps']
        assert g['rerun_vs_stored']['tilt_abs']['max'] == pytest.approx(0.5)      # c: 1.5 vs 1.0
        assert g['port_vs_stored']['tilt_abs']['max'] == pytest.approx(0.3)       # b: 20.3 vs 20.0
        assert g['port_vs_rerun']['tilt_abs']['max'] == pytest.approx(0.5)        # c: 1.0 vs 1.5
        assert g['rerun_vs_stored']['over_study_repeat'] == 1
        assert g['port_vs_stored']['over_study_repeat'] == 1
        assert g['port_vs_rerun']['over_study_repeat'] == 1

    def test_the_cards_are_the_flips_and_the_ports_largest_gaps(self):
        stored = {k: sealed(3.0) for k in 'abcdef'}
        stored['f'] = sealed(7.7)
        rerun = {k: est(3.0) for k in 'abcdef'}
        rerun['f'] = est(7.75)                                  # a flip for the re-run only
        port = {'a': est(3.4), 'b': est(3.3), 'c': est(3.2), 'd': est(3.1), 'e': est(3.0), 'f': est(7.7)}
        s = j5.repeat(port, stored, rerun, {k: 'fine' for k in 'abcdef'})
        assert [c['pano_id'] for c in s['cards']] == ['a', 'b', 'c', 'f']
        f = s['cards'][-1]
        assert (f['stored_tilt_deg'], f['rerun_tilt_deg'], f['port_tilt_deg']) == (7.7, 7.75, 7.7)

    def test_mismatched_card_sets_are_refused(self):
        with pytest.raises(ValueError, match='different cards'):
            j5.repeat({'a': est(1)}, {'a': sealed(1)}, {'b': est(1)}, {})

    def test_the_study_csv_reads_in_the_ports_shape(self, tmp_path):
        p = tmp_path / 'e.csv'
        p.write_text('pano_id,estimator,tilt_deg,direction,confidence\n1,geocalib,2.5,10.0,0.7\n1,lines,9,1,0.1\n',
                     encoding='utf-8')
        assert j5.read_study_as_port(str(p)) == {'1': {'tilt_deg': 2.5, 'direction_deg': 10.0}}


def make_card(tmp_path, pid, size=(8, 4)):
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.full((size[1], size[0], 3), 100, np.uint8)).save(buf, format='JPEG')
    jpeg = buf.getvalue()
    text = 'window.PANO = "data:image/jpeg;base64,%s";\n' % base64.b64encode(jpeg).decode('ascii')
    path = tmp_path / (pid + '.js')
    path.write_bytes(text.encode('ascii'))
    return path, {'width': size[0], 'height': size[1], 'jpeg_sha256': hashlib.sha256(jpeg).hexdigest(),
                  'js_sha256': hashlib.sha256(text.encode('ascii')).hexdigest()}


class TestCards:

    def test_a_good_card_decodes_at_its_size(self, tmp_path):
        path, expect = make_card(tmp_path, '1')
        eq = j5.decode_card(j5.card_jpeg(str(path), expect), expect)
        assert eq.shape == (4, 8, 3) and eq.dtype == np.uint8

    def test_a_changed_js_file_is_refused(self, tmp_path):
        path, expect = make_card(tmp_path, '1')
        path.write_bytes(path.read_bytes() + b' ')
        with pytest.raises(j5.CardMismatch, match='.js file'):
            j5.card_jpeg(str(path), expect)

    def test_a_different_jpeg_is_refused(self, tmp_path):
        path, expect = make_card(tmp_path, '1')
        with pytest.raises(j5.CardMismatch, match='JPEG'):
            j5.card_jpeg(str(path), dict(expect, jpeg_sha256='0' * 64))

    def test_the_wrong_size_is_refused(self, tmp_path):
        path, expect = make_card(tmp_path, '1')
        with pytest.raises(j5.CardMismatch, match='decoded'):
            j5.decode_card(j5.card_jpeg(str(path), expect), dict(expect, width=16))

    def test_a_missing_or_extra_card_stops_before_any_is_used(self, tmp_path):
        _, e1 = make_card(tmp_path, '1')
        _, e2 = make_card(tmp_path, '2')
        assert sorted(j5.check_cards(str(tmp_path), {'1': e1, '2': e2})) == ['1', '2']
        with pytest.raises(j5.CardMismatch, match='not the ones'):
            j5.check_cards(str(tmp_path), {'1': e1})
        with pytest.raises(j5.CardMismatch, match='not the ones'):
            j5.check_cards(str(tmp_path), {'1': e1, '2': e2, '3': e2})

    def test_nothing_is_written_inside_the_panorama_directory(self, tmp_path):
        with pytest.raises(SystemExit, match='inside the panorama directory'):
            j5.run_estimates(str(tmp_path), 'unused.csv', str(tmp_path / 'out.csv'), str(tmp_path.parent / 'r.json'),
                             'cpu')

    def test_another_drive_is_not_inside(self, monkeypatch):
        monkeypatch.setattr(j5.os.path, 'commonpath', lambda paths: (_ for _ in ()).throw(ValueError('drives')))
        assert j5._inside('C:/a/b', 'D:/a') is False

    def test_the_sha256_file_refuses_a_card_listed_twice(self, tmp_path):
        p = tmp_path / 's.csv'
        p.write_text('pano_id,width,height,jpeg_sha256,js_sha256\n1,8,4,a,b\n1,8,4,a,b\n', encoding='utf-8')
        with pytest.raises(ValueError, match='twice'):
            j5.read_sha256(str(p))


# ---------------------------------------------------------------------------------------------------------------------
# The committed run
# ---------------------------------------------------------------------------------------------------------------------

def assert_close(got, want, path='summary'):
    """Equal structure and values, floats to a relative 1e-9."""
    if isinstance(want, dict):
        assert isinstance(got, dict) and sorted(got) == sorted(want), path
        for k in want:
            assert_close(got[k], want[k], '%s.%s' % (path, k))
    elif isinstance(want, list):
        assert isinstance(got, list) and len(got) == len(want), path
        for i, (g, w) in enumerate(zip(got, want)):
            assert_close(g, w, '%s[%d]' % (path, i))
    elif isinstance(want, float) and not isinstance(want, bool):
        assert got == pytest.approx(want, rel=1e-9, abs=1e-12), path
    else:
        assert got == want, path


def test_assert_close_sees_a_real_difference():
    assert_close({'a': [1.0, {'b': 2}]}, {'a': [1.0 + 1e-13, {'b': 2}]})
    for bad in ({'a': [1.001, {'b': 2}]}, {'a': [1.0, {'b': 3}]}, {'a': [1.0]}, {'c': 1}):
        with pytest.raises(AssertionError):
            assert_close(bad, {'a': [1.0, {'b': 2}]})


@pytest.fixture(scope='module')
def summary():
    with open(os.path.join(DATA, 'score.json'), encoding='utf-8') as f:
        return json.load(f)


@pytest.fixture(scope='module')
def report():
    with open(REPORT, encoding='utf-8') as f:
        return f.read()


class TestTheCommittedRun:

    def test_the_summary_is_what_the_committed_inputs_give(self, summary):
        with open(os.path.join(DATA, 'verdicts_jonf_2026-12-12.json'), encoding='utf-8') as f:
            verdicts = json.load(f)['verdicts']
        again = j5.score(j5.read_port(os.path.join(DATA, 'port-estimates.csv')),
                         j5.read_study(os.path.join(DATA, 'estimates_2026-12-12.csv')), verdicts)
        # Close, not equal: arccos and percentiles differ in the last bits between Windows and Linux numpy (the first CI
        # run of this test failed on the up-vector p90 at the 12th significant digit).
        assert_close(json.loads(json.dumps(again)), summary)

    def test_one_row_per_card_of_the_sheet(self):
        with open(os.path.join(DATA, 'port-estimates.csv'), newline='', encoding='utf-8') as f:
            ids = [r['pano_id'] for r in csv.DictReader(f)]
        assert len(ids) == len(set(ids)) == 100
        assert sorted(ids) == sorted(j5.read_sha256(os.path.join(DATA, 'panos_sha256.csv')))

    def test_the_run_record_names_the_model(self):
        with open(os.path.join(DATA, 'run.json'), encoding='utf-8') as f:
            run = json.load(f)
        assert run['cards'] == 100 and run['model']['weights_sha256'] and run['model']['geocalib_commit']

    def test_the_report_quotes_the_run_time(self, report):
        with open(os.path.join(DATA, 'run.json'), encoding='utf-8') as f:
            run = json.load(f)
        assert 'in %.0f s for the 100' % run['estimate_seconds'] in report


@pytest.fixture(scope='module')
def rsummary():
    with open(os.path.join(DATA, 'study-rerun-score.json'), encoding='utf-8') as f:
        return json.load(f)


class TestTheCommittedRepeat:
    """The study's own code run once more (2026-12-15): its committed summary and the report's part on it."""

    def test_the_summary_is_what_the_committed_inputs_give(self, rsummary):
        with open(os.path.join(DATA, 'verdicts_jonf_2026-12-12.json'), encoding='utf-8') as f:
            verdicts = json.load(f)['verdicts']
        again = j5.repeat(j5.read_port(os.path.join(DATA, 'port-estimates.csv')),
                          j5.read_study(os.path.join(DATA, 'estimates_2026-12-12.csv')),
                          j5.read_study_as_port(os.path.join(DATA, 'study-rerun-estimates_2026-12-15.csv')), verdicts)
        assert_close(json.loads(json.dumps(again)), rsummary)

    def test_the_rerun_is_the_file_its_record_names(self):
        with open(os.path.join(DATA, 'study-rerun-run.json'), encoding='utf-8') as f:
            run = json.load(f)
        with open(os.path.join(DATA, run['output']), 'rb') as f:
            assert hashlib.sha256(f.read()).hexdigest() == run['output_sha256']
        assert run['cards'] == 100 and run['runs'] == 1 and run['study_commit'].startswith('26cdb2c')
        ids = j5.read_study(os.path.join(DATA, run['output']))
        assert sorted(ids) == sorted(j5.read_sha256(os.path.join(DATA, 'panos_sha256.csv')))

    def test_every_quoted_number_is_in_the_markdown(self, rsummary, report):
        missing = [(k, v) for k, v in j5.repeat_report_numbers(rsummary).items() if v not in report]
        assert not missing, missing

    def test_a_value_off_by_one_is_not_found(self, rsummary, report):
        import re
        survivors = []
        for k, frag in j5.repeat_report_numbers(rsummary).items():
            i = list(re.finditer(r'\d', frag))[-1].start()
            bumped = frag[:i] + str((int(frag[i]) + 1) % 10) + frag[i + 1:]
            if bumped in report:
                survivors.append((k, bumped))
        assert not survivors, survivors


class TestReportMatchesTheArtifact:

    def test_every_quoted_number_is_in_the_markdown(self, summary, report):
        missing = [(k, v) for k, v in j5.report_numbers(summary).items() if v not in report]
        assert not missing, missing

    def test_a_value_off_by_one_is_not_found(self, summary, report):
        import re
        survivors = []
        for k, frag in j5.report_numbers(summary).items():
            m = list(re.finditer(r'\d', frag))
            if not m:
                continue
            i = m[-1].start()
            bumped = frag[:i] + str((int(frag[i]) + 1) % 10) + frag[i + 1:]
            if bumped in report:
                survivors.append((k, bumped))
        assert not survivors, survivors
