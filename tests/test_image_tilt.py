"""sidewalk_panorama_tools.image_tilt without torch or GeoCalib: the estimator's numpy core (#270 PR A).

The estimator is ported from sidewalk-auto-labeler's ``scripts/image_tilt_study.py`` at e959f9a (PR 226), GeoCalib
path only. Everything here runs on the base install with no network, no GeoCalib and no weights: the model sits
behind one seam, ``calibrate(views) -> (up_cam, sigma_roll, sigma_pitch)``, and these tests hand it fakes.

``Study`` below is a line-by-line transcription of the study's own functions, in the study's frame (right, down,
forward); change it only against a newer study commit, and cite it. The port works in pano_pose's RFU frame, so the
two are compared through ``RDF_TO_RFU``. Test numbers follow the plan on issue 270.

The model and the renderer together, against the study, are in the opt-in test at the bottom
(``SIDEWALK_LIVE_TILT_TESTS=1``); the wrapper's torch side is tests/test_image_tilt_torch.py.
"""

import gc
import json
import math
import os
import subprocess
import sys
import weakref

import numpy as np
import pytest

import pano_pose
from sidewalk_panorama_tools import geometry
from sidewalk_panorama_tools import image_tilt as it
from sidewalk_panorama_tools import pose

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(REPO_ROOT, 'tests', 'fixtures', 'image_tilt')
GOLDEN = os.path.join(FIXTURES, 'golden_tilts.json')

STUDY_COMMIT = 'e959f9a8d71f84ddbe84d58749e171a8624a395f'

# The study's frame (right, down, forward) to pano_pose's (right, forward, up): a proper rotation, so minimal
# rotations, cross products and angles carry over exactly.
RDF_TO_RFU = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]])


# ---------------------------------------------------------------------------------------------------------------------
# The study, transcribed (scripts/image_tilt_study.py at e959f9a; frame: right, down, forward)
# ---------------------------------------------------------------------------------------------------------------------

class Study:
    LEVEL_UP = np.array([0.0, -1.0, 0.0])
    VIEW_YAWS = (0.0, 90.0, 180.0, 270.0)
    VIEW_FOV_DEG = 90.0
    VIEW_PX = 512
    GEOCALIB_CANDIDATES = ([(0, 0)] + [(45, d) for d in (0, 90, 180, 270)]
                           + [(90, d) for d in (45, 135, 225, 315)])

    @staticmethod
    def unit(v):
        v = np.asarray(v, dtype=float)
        return v / np.linalg.norm(v, axis=-1, keepdims=True)

    @staticmethod
    def angle_deg(a, b):
        return np.degrees(np.arccos(np.clip(np.sum(Study.unit(a) * Study.unit(b), axis=-1), -1.0, 1.0)))

    @staticmethod
    def rodrigues(axis, angle_rad):
        k = Study.unit(axis)
        K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
        return np.eye(3) + math.sin(angle_rad) * K + (1 - math.cos(angle_rad)) * (K @ K)

    @staticmethod
    def rotation_taking(a, b):
        a, b = Study.unit(a), Study.unit(b)
        ax = np.cross(a, b)
        s = np.linalg.norm(ax)
        if s < 1e-12:
            if np.dot(a, b) > 0:
                return np.eye(3)
            perp = np.cross(a, [1.0, 0, 0]) if abs(a[0]) < 0.9 else np.cross(a, [0, 0, 1.0])
            return Study.rodrigues(perp, math.pi)
        return Study.rodrigues(ax / s, math.atan2(s, float(np.dot(a, b))))

    @staticmethod
    def up_from_tilt(tilt_deg, dir_deg):
        t, d = math.radians(tilt_deg), math.radians(dir_deg)
        return np.array([math.sin(t) * math.sin(d), -math.cos(t), math.sin(t) * math.cos(d)])

    @staticmethod
    def view_matrix(yaw_deg):
        y = math.radians(yaw_deg)
        return np.array([[math.cos(y), 0.0, math.sin(y)],
                         [0.0, 1.0, 0.0],
                         [-math.sin(y), 0.0, math.cos(y)]])

    @staticmethod
    def combine_ups(ups, sigmas_deg, reject_sigma=3.0):
        U = Study.unit(np.asarray(ups, dtype=float))
        s = np.maximum(np.asarray(sigmas_deg, dtype=float), 0.1)
        w = 1.0 / s ** 2
        medoid = U[int(np.argmin([Study.angle_deg(U, u).sum() for u in U]))]
        keep = Study.angle_deg(U, medoid) <= reject_sigma * np.maximum(s, 2.0)
        if not keep.any():
            keep[:] = True
        for _ in range(2):
            m = Study.unit((U[keep] * w[keep, None]).sum(0))
            new = Study.angle_deg(U, m) <= reject_sigma * np.maximum(s, 2.0)
            if not new.any():
                break
            keep = new
        m = Study.unit((U[keep] * w[keep, None]).sum(0))
        sig = 1.0 / math.sqrt(w[keep].sum())
        if keep.sum() > 1:
            chi2 = float(np.sum((Study.angle_deg(U[keep], m) / s[keep]) ** 2)) / (2 * (keep.sum() - 1))
            sig *= math.sqrt(max(1.0, chi2))
        return m, float(sig), int(keep.sum())

    # GeoCalibEstimator.four_views / coarse and run_estimator, with the model call replaced by `calibrate(M)`,
    # which gets the frame M (b_pano = M @ b_frame) instead of rendered pixels and returns the raw outputs.
    @staticmethod
    def four_views(M, calibrate):
        g, sr, sp = calibrate(M)
        ups, sig = [], []
        for k, yaw in enumerate(Study.VIEW_YAWS):
            ups.append(Study.view_matrix(yaw) @ Study.unit(g[k]))
            s = math.degrees(math.sqrt((sr[k] ** 2 + sp[k] ** 2) / 2.0))
            sig.append(s if math.isfinite(s) else 90.0)
        up, s, n = Study.combine_ups(ups, sig)
        return up, s, n, float(np.mean(sig))

    @staticmethod
    def run(calibrate):
        """-> dict(up, sigma_deg, support, pass1_up, frame_index, scores), up in the study frame."""
        best, scores = None, []
        for i, (tilt, d) in enumerate(Study.GEOCALIB_CANDIDATES):
            C = Study.rotation_taking(Study.LEVEL_UP, Study.up_from_tilt(tilt, d))
            up, s, n, q = Study.four_views(C, calibrate)
            scores.append(q)
            if best is None or q < best[0]:
                best = (q, {'up': Study.unit(C @ up), 'sigma_deg': s, 'support': n}, i)
        r1, frame = best[1], best[2]
        G = Study.rotation_taking(Study.LEVEL_UP, r1['up'])
        up, s, n, _ = Study.four_views(G, calibrate)
        return {'up': Study.unit(G @ up), 'sigma_deg': s, 'support': n, 'pass1_up': r1['up'],
                'pass1_sigma_deg': r1['sigma_deg'], 'pass1_support': r1['support'], 'frame_index': frame,
                'scores': scores}


def rfu(v_rdf):
    return RDF_TO_RFU @ np.asarray(v_rdf, dtype=float)


def angle(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    c = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


# ---------------------------------------------------------------------------------------------------------------------
# Fakes for the calibrate seam
# ---------------------------------------------------------------------------------------------------------------------

LEVEL_CAM = np.array([0.0, -1.0, 0.0])      # GeoCalib's up in its camera frame (right, down, forward) when level


class Scripted:
    """A calibrate that returns, call by call, what a script says: ``script[i]`` is (up_cam (4, 3), sigma_roll (4,),
    sigma_pitch (4,)) or an exception instance to raise. Records the views it was handed."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.seen = []

    def __call__(self, views):
        self.seen.append(views)
        item = self.script[self.calls]
        self.calls += 1
        if isinstance(item, BaseException):
            raise item
        up, sr, sp = item
        return np.array(up, float), np.array(sr, float), np.array(sp, float)


def level_call(sigma_deg=1.0):
    s = math.radians(sigma_deg)
    return [LEVEL_CAM] * 4, [s] * 4, [s] * 4


def call_with_sigmas(sigmas_deg, ups=None):
    s = [math.radians(x) for x in sigmas_deg]
    return (ups if ups is not None else [LEVEL_CAM] * 4), s, s


@pytest.fixture
def no_pixels(monkeypatch):
    """render_views returning blank views: for the scripted fakes, which never look at the pixels (40 real renders
    take about 3 s). render_views itself is tested in TestFrames and, for real, in TestEndToEnd."""
    monkeypatch.setattr(it, 'render_views', lambda pano, frame: np.zeros((4, 512, 512, 3), np.uint8))


def small_pano(width=2048, height=None):
    """A grey pano: the scripted fakes never look at the pixels, so the smallest valid array keeps tests fast."""
    return np.full((height or 8, width, 3), 128, np.uint8)


# ---------------------------------------------------------------------------------------------------------------------
# 1. combine_ups
# ---------------------------------------------------------------------------------------------------------------------

def up(t, d):
    return it.up_from_tilt(t, d)


class TestCombineUps:

    def test_the_studys_doctest(self):
        u, s, n = it.combine_ups([up(5, 90)] * 3 + [up(40, 0)], [1, 1, 1, 1])
        assert round(it.tilt_and_direction(u)[0], 6) == 5.0 and n == 3

    def test_identical_views_give_the_view_and_the_inverse_variance_sigma(self):
        u, s, n = it.combine_ups([up(7, 30)] * 4, [2.0, 2.0, 2.0, 2.0])
        assert np.allclose(u, up(7, 30), atol=1e-12) and n == 4
        assert s == pytest.approx(1.0, abs=1e-12)          # 1 / sqrt(4 / 2**2), chi-square 0, not inflated

    def test_the_sigma_floor_is_a_tenth_of_a_degree(self):
        u, s, n = it.combine_ups([up(3, 0)] * 2, [0.01, 0.01])
        assert s == pytest.approx(0.1 / math.sqrt(2), abs=1e-12)

    def test_disagreement_inflates_the_sigma_by_the_reduced_chi_square(self):
        # Two views 4 degrees apart, sigma 1 each: mean in the middle, 2 degrees from each; chi2 = (4 + 4) / (2 * 1).
        u, s, n = it.combine_ups([up(2, 0), up(2, 180)], [1.0, 1.0])
        assert n == 2 and angle(u, it.LEVEL_UP_RFU) == pytest.approx(0.0, abs=1e-9)
        assert s == pytest.approx(math.sqrt(2.0), abs=1e-9)   # (1 / sqrt 2) * sqrt(4); (n - 1) dof would give 2

    def test_the_mean_is_inverse_variance_weighted(self):
        # Sigma 1 and 2, 4 degrees apart in one plane: the mean sits 4 * (1 / 1) / (1 / 1 + 1 / 4) = 3.2 degrees from
        # the sigma-2 view, 0.8 from the sigma-1 view (small-angle exact enough at 1e-3; a plain mean gives 2 and 2).
        u, s, n = it.combine_ups([up(0, 0), up(4, 0)], [1.0, 2.0])
        assert n == 2
        assert angle(u, up(0, 0)) == pytest.approx(0.8, abs=2e-3)

    @pytest.mark.parametrize('offset, kept', [(5.99, 2), (6.01, 1)])
    def test_the_two_degree_floor(self, offset, kept):
        # Sigma 0.5 is floored at 2 degrees for the tolerance: 3 * 2 = 6 degrees. Without the floor it would be 1.5.
        views = [up(0, 0)] * 2 + [up(offset, 90)]
        u, s, n = it.combine_ups(views, [0.5, 0.5, 0.5])
        assert n == 2 + (kept == 2)

    @pytest.mark.parametrize('offset, kept', [(8.99, True), (9.01, False)])
    def test_the_three_sigma_line(self, offset, kept):
        # The outlier's own sigma is 3, so its tolerance is 9 degrees (2.5 sigma would be 7.5).
        views = [up(0, 0)] * 3 + [up(offset, 90)]
        u, s, n = it.combine_ups(views, [1.0, 1.0, 1.0, 3.0])
        assert n == (4 if kept else 3)

    def test_antipodal_views_have_no_mean(self):
        # The one way the rejection loop can empty (200,000 random trials found none other; reports/
        # 2026-12-12-image-tilt-port-parity.md): two opposite views, both inside the medoid's tolerance, sum to zero.
        with np.errstate(invalid='ignore', divide='ignore'):
            u, s, n = it.combine_ups([up(0, 0), -up(0, 0)], [61.0, 61.0])
        assert not np.isfinite(u).all() and n == 2

    # Four-view sets where the number of rejection rounds changes the kept set: the first three keep three views after
    # one round and two after the study's two; the last keeps three after two rounds and two after a third. Found by
    # searching 200,000 random sets (seed 5; review 1 of PR 271 measured 82 such for one round and 1 for three).
    ROUND_CASES = [
        ([(27.85891928733086, 221.39202956919684), (8.56067063171613, 15.76906362078371),
          (2.3476614827519846, 355.3648373660039), (10.226295601243242, 347.65454123990804)],
         [0.24506988478817412, 0.19276967504786308, 1.5703068209385356, 4.58728834061646], 2),
        ([(16.047273202659042, 352.8343621715497), (12.122577980482198, 347.66188180454094),
          (25.218489806999628, 200.7053464430011), (17.62950721323379, 8.439663759982267)],
         [0.13502784994243439, 1.5120512779692605, 0.26567394387584625, 0.0637442143168366], 2),
        ([(12.78281459086666, 341.6917662543975), (28.584960931964616, 218.2789953034521),
          (15.33095064397214, 318.7305800876316), (18.24103548873674, 138.01300253713183)],
         [1.5167171777600887, 16.90717623645162, 0.05680604838165236, 7.132391851500604], 2),
        ([(1.7537375242899067, 77.9123803986253), (8.804642596274338, 47.26365780905538),
          (6.984679490386235, 66.18604310033705), (8.013869310404385, 113.27523107723898)],
         [1.3948681887724343, 4.0437448883235065, 1.46208379276742, 0.05430714272444164], 3),
    ]

    @pytest.mark.parametrize('views, sig, kept', ROUND_CASES)
    def test_exactly_two_rejection_rounds(self, views, sig, kept):
        ups_rdf = [Study.up_from_tilt(t, d) for t, d in views]
        want = Study.combine_ups(ups_rdf, sig)
        got = it.combine_ups([rfu(u) for u in ups_rdf], sig)
        assert want[2] == got[2] == kept
        assert np.allclose(got[0], rfu(want[0]), atol=1e-12) and got[1] == pytest.approx(want[1], rel=1e-9)

    def test_two_views_that_disagree_go_to_the_lower_sigma(self):
        # Two views only (the study always had four): with two views their summed angles tie exactly, and the
        # study's argmin picked whichever rounded lower, so rotating both inputs could change the answer (review 1 of
        # PR 271). A tie now goes to the lower sigma, then to the first view.
        rng = np.random.default_rng(271)
        for _ in range(500):
            a, b = up(rng.uniform(0, 30), rng.uniform(0, 360)), up(rng.uniform(0, 30), rng.uniform(0, 360))
            if Study.angle_deg(a, b) < 20:
                continue
            R = Study.rodrigues(Study.unit(rng.normal(size=3)), rng.uniform(0, math.pi))
            for A, B in ((a, b), (R @ a, R @ b)):
                u, s, n = it.combine_ups([A, B], [5.0, 0.5])
                assert n == 1 and np.allclose(u, Study.unit(B), atol=1e-12)
                u, s, n = it.combine_ups([A, B], [1.0, 1.0])
                assert n == 1 and np.allclose(u, Study.unit(A), atol=1e-12)

    # Four views whose two lowest summed angles are within 1e-4 degrees of each other, the tie window fix round 1 used
    # (found among 300,000 random sets, review 2 of PR 271, R2-2). The study takes whichever sum rounds lower; that
    # window moved the answer 13.5 and 12.8 degrees. The tie rule is for two views only, so four stay the study's.
    FOUR_VIEW_NEAR_TIES = [
        ([(2.742712668260733, 19.318244910675396), (22.874492339221323, 115.85623479022898),
          (10.60223608911841, 108.19401866793888), (7.010773041468022, 324.07190305318676)],
         [1.4873169593465296, 0.31969862390159015, 0.06805623802562058, 1.6815858838453115], 2),
        ([(18.68135581033456, 319.0017578234249), (6.888673336865262, 343.88885561370955),
          (28.462350534640066, 118.59120101453452), (29.512706072499046, 313.90533817301736)],
         [0.6012738705564148, 0.0821475113695676, 1.0849150416429136, 0.05021119445455453], 1),
    ]

    @pytest.mark.parametrize('views, sig, kept', FOUR_VIEW_NEAR_TIES)
    def test_a_four_view_near_tie_is_the_studys(self, views, sig, kept):
        ups_rdf = [Study.up_from_tilt(t, d) for t, d in views]
        U = np.array([rfu(u) for u in ups_rdf])
        sums = sorted(float(it._angle_deg(U, u).sum()) for u in U)
        assert sums[1] - sums[0] < 1e-4                                 # a near tie
        want = Study.combine_ups(ups_rdf, sig)
        got = it.combine_ups(U, sig)
        assert want[2] == kept and got[2] == kept
        assert angle(got[0], rfu(want[0])) < 1e-9

    @pytest.mark.parametrize('seed', range(40))
    def test_equals_the_study_on_random_views(self, seed):
        # One, three or four views; two views tie on the medoid by construction (the test above).
        rng = np.random.default_rng(seed)
        n = int(rng.choice([1, 3, 4]))
        ups_rdf = [Study.up_from_tilt(rng.uniform(0, 30), rng.uniform(0, 360)) for _ in range(n)]
        sig = list(np.exp(rng.uniform(math.log(0.05), math.log(20), n)))
        want = Study.combine_ups(ups_rdf, sig)
        got = it.combine_ups([rfu(u) for u in ups_rdf], sig)
        assert np.allclose(got[0], rfu(want[0]), atol=1e-12)
        assert got[1] == pytest.approx(want[1], abs=1e-12) and got[2] == want[2]


# ---------------------------------------------------------------------------------------------------------------------
# 2-3. The pose helpers, tilt and direction
# ---------------------------------------------------------------------------------------------------------------------

class TestPoseFromUp:

    def test_round_trip_away_from_ninety_degrees_of_pitch(self):
        rng = np.random.default_rng(270)
        for _ in range(1000):
            p, r = rng.uniform(-85, 85), rng.uniform(-179.9, 179.9)
            p2, r2 = pano_pose.pose_from_up(pano_pose.up_from_pose(p, r))
            assert p2 == pytest.approx(p, abs=1e-9)
            assert pano_pose.wrap_deg(r2 - r) == pytest.approx(0.0, abs=1e-9)

    def test_up_from_pose_is_where_rig_from_gravity_puts_world_up(self):
        rng = np.random.default_rng(1)
        for _ in range(200):
            p, r = rng.uniform(-89, 89), rng.uniform(-180, 180)
            assert np.allclose(pano_pose.rig_from_gravity(p, r) @ [0.0, 0.0, 1.0], pano_pose.up_from_pose(p, r),
                               atol=1e-13)

    def test_the_signs(self):
        # pitch > 0 = nose down, so world up, seen from the rig, leans BACK (u_f < 0); roll > 0 = left side up, so
        # the rig's own up tips right and world up, seen from the rig, leans LEFT (u_r < 0).
        assert pano_pose.up_from_pose(10.0, 0.0)[1] < 0
        assert pano_pose.up_from_pose(0.0, 10.0)[0] < 0
        assert pano_pose.pose_from_up(pano_pose.up_from_pose(10.0, 0.0)) == pytest.approx((10.0, 0.0), abs=1e-12)
        assert pano_pose.pose_from_up(pano_pose.up_from_pose(0.0, 10.0)) == pytest.approx((0.0, 10.0), abs=1e-12)

    def test_pose_from_up_normalises(self):
        assert pano_pose.pose_from_up(3.0 * pano_pose.up_from_pose(4.0, -7.0)) == pytest.approx((4.0, -7.0), abs=1e-12)

    def test_pose_re_exports_both(self):
        assert pose.up_from_pose is pano_pose.up_from_pose and pose.pose_from_up is pano_pose.pose_from_up


class TestTiltAndDirection:

    @pytest.mark.parametrize('t, d', [(10, 90), (45, 225), (81, 354), (5, 45)])
    def test_the_lean_direction_is_tilt_above_the_gravity_horizon(self, t, d):
        u = it.up_from_tilt(t, d)
        p, r = pano_pose.pose_from_up(u)
        b, el = pano_pose.rig_to_gravity(d, 0.0, p, r)
        assert el == pytest.approx(t, abs=1e-9)
        tilt, direction = it.tilt_and_direction(u)
        assert tilt == pytest.approx(t, abs=1e-9)
        assert pano_pose.wrap_deg(direction - d) == pytest.approx(0.0, abs=1e-9)
        assert -180.0 < direction <= 180.0

    def test_up_from_tilt_is_the_studys_in_rfu(self):
        for t, d in [(0, 0), (10, 90), (45, 225), (81, -6), (90, 0), (33, 300)]:
            assert np.array_equal(it.up_from_tilt(t, d), rfu(Study.up_from_tilt(t, d)))

    def test_the_estimates_pitch_and_roll_come_from_its_up(self):
        e = it.TiltEstimate.__new__(it.TiltEstimate)
        object.__setattr__(e, 'up_rfu', tuple(pano_pose.up_from_pose(6.0, -2.5)))
        assert (e.pitch_deg, e.roll_deg) == pytest.approx((6.0, -2.5), abs=1e-9)


# ---------------------------------------------------------------------------------------------------------------------
# 4. Frames, views and the camera conversion
# ---------------------------------------------------------------------------------------------------------------------

class TestFrames:

    def test_the_candidates_are_the_studys(self):
        assert [tuple(map(float, c)) for c in it.CANDIDATE_FRAMES] == [
            (float(t), float(d)) for t, d in Study.GEOCALIB_CANDIDATES]

    def test_every_candidate_matrix_is_the_studys_minimal_rotation(self):
        for t, d in it.CANDIDATE_FRAMES:
            want = RDF_TO_RFU @ Study.rotation_taking(Study.LEVEL_UP, Study.up_from_tilt(t, d)) @ RDF_TO_RFU.T
            assert np.allclose(it.candidate_frame(t, d), want, atol=1e-14)

    @pytest.mark.parametrize('seed', range(5))
    def test_the_pass_two_frame_is_the_studys_for_any_up(self, seed):
        u = Study.unit(np.random.default_rng(seed).normal(size=3))
        want = RDF_TO_RFU @ Study.rotation_taking(Study.LEVEL_UP, u) @ RDF_TO_RFU.T
        assert np.allclose(it.rotation_taking(it.LEVEL_UP_RFU, rfu(u)), want, atol=1e-14)

    def test_a_frame_built_from_the_pose_is_not_the_same_frame(self):
        # Why the frames are minimal rotations: at a 90 degree candidate the pose-built frame is twisted 45 degrees.
        C = it.candidate_frame(90, 45)
        p, r = pano_pose.pose_from_up(C @ it.LEVEL_UP_RFU)
        G = pano_pose.rig_from_gravity(p, r)
        twist = math.degrees(math.acos(max(-1.0, min(1.0, (np.trace(C.T @ G) - 1) / 2))))
        assert twist > 30.0

    def test_the_views(self):
        assert it.VIEW_YAWS == (0.0, 90.0, 180.0, 270.0)
        assert (it.VIEW_SIZE_PX, it.VIEW_FOV_DEG) == (512, 90.0)
        assert it.FOCAL_PX == (Study.VIEW_PX / 2) / math.tan(math.radians(Study.VIEW_FOV_DEG) / 2)

    def test_each_views_rays_are_the_studys(self):
        f = (512 / 2) / math.tan(math.radians(45.0))
        c = np.arange(512) + 0.5 - 256
        xx, yy = np.meshgrid(c, c)
        for yaw in Study.VIEW_YAWS:
            b = Study.unit(np.stack([xx, yy, np.full_like(xx, f)], axis=-1) @ Study.view_matrix(yaw).T)
            got = geometry.view_rays(it.view_for_yaw(yaw))
            assert np.allclose(got, b @ RDF_TO_RFU.T, atol=1e-12)

    def test_render_views_hands_the_frame_to_render_view_in_the_studys_order(self, monkeypatch):
        calls = []

        def spy(pano, view, tilt=None, antialias=True):
            calls.append((view, tilt, antialias))
            return np.zeros((view.height, view.width, 3), np.uint8)

        monkeypatch.setattr(geometry, 'render_view', spy)
        C = it.candidate_frame(45, 90)
        views = it.render_views(small_pano(), C)
        assert views.shape == (4, 512, 512, 3) and views.dtype == np.uint8
        assert [c[0].yaw_deg for c in calls] == list(it.VIEW_YAWS)
        assert all(c[0] == geometry.View(c[0].yaw_deg, 0.0, 90.0, 512, 512) for c in calls)
        assert all(np.array_equal(c[1], C) for c in calls)
        assert all(c[2] is False for c in calls)           # the pano was reduced once already (test 8)

    @pytest.mark.parametrize('g', [(0.3, -0.9, 0.1), (-0.2, -0.95, -0.25), (0.0, -1.0, 0.0), (0.7, 0.1, 0.7)])
    def test_the_camera_conversion_is_the_studys(self, g):
        for yaw in Study.VIEW_YAWS:
            want = rfu(Study.view_matrix(yaw) @ Study.unit(g))
            assert np.allclose(it.camera_up_to_rfu(g, yaw), want, atol=1e-15)


# ---------------------------------------------------------------------------------------------------------------------
# 7. End to end on a direction-coded pano, against the study's algorithm
# ---------------------------------------------------------------------------------------------------------------------

def misreport(up_cam):
    """How the study found the model errs: it reports a tilt t as t * (1 - (t / 60)^2), toward the same side, and
    calls anything past 60 degrees upright; its sigma rises with t. -> (reported up_cam, sigma_deg).

    The sigma is rounded to the whole degree of t so that frames the geometry makes exactly equal stay exactly equal
    when the tilt is decoded from pixels (the frame order then breaks the tie, in the port and in the study alike);
    ``test_no_view_sits_on_a_rounding_edge`` keeps every case clear of the rounding edges."""
    u = Study.unit(up_cam)
    t = math.degrees(math.acos(max(-1.0, min(1.0, float(-u[1])))))
    sigma = 0.5 + round(t) / 10.0
    if t > 60.0:
        return LEVEL_CAM.copy(), sigma
    h = u - np.dot(u, LEVEL_CAM) * LEVEL_CAM
    if np.linalg.norm(h) < 1e-12:
        return LEVEL_CAM.copy(), sigma
    r = math.radians(t * (1.0 - (t / 60.0) ** 2))
    return math.cos(r) * LEVEL_CAM + math.sin(r) * h / np.linalg.norm(h), sigma


def analytic_calibrate(true_up_rfu):
    """The study-side fake: each view's true up from the frame alone (no pixels), then ``misreport``."""
    u = RDF_TO_RFU.T @ np.asarray(true_up_rfu, float)

    def calibrate(M):
        g, sr, sp = [], [], []
        for yaw in Study.VIEW_YAWS:
            rep, s = misreport((M @ Study.view_matrix(yaw)).T @ u)
            g.append(rep)
            sr.append(math.radians(s))
            sp.append(math.radians(s))
        return np.array(g), np.array(sr), np.array(sp)
    return calibrate


def direction_coded_pano(true_up_rfu, width=8192):
    """An equirect (rig frame) whose RGB encodes each pixel's WORLD direction, (w + 1) / 2 * 255 per RFU axis, for a
    rig whose world up is ``true_up_rfu``."""
    h = width // 2
    R = it.rotation_taking(it.LEVEL_UP_RFU, true_up_rfu)       # v_rig = R @ v_world
    lon = np.radians((np.arange(width) + 0.5) / width * 360.0 - 180.0).astype(np.float32)
    lat = np.radians(90.0 - (np.arange(h) + 0.5) / h * 180.0).astype(np.float32)
    out = np.empty((h, width, 3), np.uint8)
    sl, cl = np.sin(lon), np.cos(lon)
    Rf = R.astype(np.float32)
    for r0 in range(0, h, 256):
        la = lat[r0:r0 + 256, None]
        rays = np.stack(np.broadcast_arrays(np.cos(la) * sl, np.cos(la) * cl, np.sin(la)), axis=-1)
        world = rays @ Rf                                       # row form of R.T @ ray
        out[r0:r0 + 256] = np.clip(np.rint((world + 1.0) * 127.5), 0, 255).astype(np.uint8)
    return out


_CAM_RAYS = None


def _camera_rays(step=4):
    global _CAM_RAYS
    if _CAM_RAYS is None:
        c = np.arange(step // 2, 512, step) + 0.5 - 256.0
        xx, yy = np.meshgrid(c, c)
        _CAM_RAYS = Study.unit(np.stack([xx, yy, np.full_like(xx, 256.0)], -1).reshape(-1, 3))
    return _CAM_RAYS


def decoding_calibrate(views):
    """The port-side fake: decode each view's rotation (camera -> world) from its pixels by Kabsch, take world up
    into the camera frame, then ``misreport``. It knows nothing of frames or yaws."""
    rays = _camera_rays()
    g, sr, sp = [], [], []
    for v in views:
        w = v[2::4, 2::4].reshape(-1, 3).astype(float) / 127.5 - 1.0     # the pixels _camera_rays() describes
        w = Study.unit(w)
        U, _, Vt = np.linalg.svd(rays.T @ w)
        D = np.diag([1.0, 1.0, np.sign(np.linalg.det(U @ Vt))])
        Rc = (U @ D @ Vt).T                                     # world = Rc @ camera
        rep, s = misreport(Rc.T @ np.array([0.0, 0.0, 1.0]))
        g.append(rep)
        sr.append(math.radians(s))
        sp.append(math.radians(s))
    return np.array(g), np.array(sr), np.array(sp)


CASES = [(0.0, 0.0), (10.0, 90.0), (45.0, 225.0), (81.0, -6.0), (90.0, 0.0)]


@pytest.fixture(scope='module')
def end_to_end():
    out = {}
    for t, d in CASES:
        truth = it.up_from_tilt(t, d)
        est = it.estimate_tilt(direction_coded_pano(truth), decoding_calibrate)
        study = Study.run(analytic_calibrate(truth))
        out[(t, d)] = (truth, est, study)
    return out


class TestEndToEnd:

    def test_no_view_sits_on_a_rounding_edge(self):
        # Every view tilt the study side sees for these cases is at least 0.05 degrees from a rounding edge, so the
        # few-hundredths decoding error cannot move a sigma.
        for t, d in CASES:
            u = RDF_TO_RFU.T @ it.up_from_tilt(t, d)
            frames = [Study.rotation_taking(Study.LEVEL_UP, Study.up_from_tilt(a, b))
                      for a, b in Study.GEOCALIB_CANDIDATES]
            r = Study.run(analytic_calibrate(it.up_from_tilt(t, d)))
            frames.append(Study.rotation_taking(Study.LEVEL_UP, r['pass1_up']))
            for M in frames:
                for yaw in Study.VIEW_YAWS:
                    cam = Study.unit((M @ Study.view_matrix(yaw)).T @ u)
                    tv = math.degrees(math.acos(max(-1.0, min(1.0, -cam[1]))))
                    assert abs(tv - math.floor(tv) - 0.5) > 0.05, (t, d, tv)
                    assert abs(tv - 60.0) > 0.05, (t, d, tv)

    def test_the_reduction_is_the_packages(self, end_to_end):
        assert all(e.reduction_factor == 5 for _, e, _ in end_to_end.values())   # 8192 / 360 against 256 pi / 180

    @pytest.mark.parametrize('t, d', CASES)
    def test_the_port_reproduces_the_study(self, end_to_end, t, d):
        truth, est, study = end_to_end[(t, d)]
        assert it.CANDIDATE_FRAMES[study['frame_index']] == est.search_frame
        assert angle(est.pass1_up_rfu, rfu(study['pass1_up'])) < 0.25
        assert angle(est.up_rfu, rfu(study['up'])) < 0.25
        assert est.views_used == study['support'] == 4

    @pytest.mark.parametrize('t, d', CASES[:4])
    def test_the_final_estimate(self, end_to_end, t, d):
        truth, est, _ = end_to_end[(t, d)]
        assert angle(est.up_rfu, truth) < 1.0
        if t >= 5:
            assert est.tilt_deg == pytest.approx(t, abs=1.0)
            assert abs(pano_pose.wrap_deg(est.direction_deg - d)) < 2.0

    def test_ninety_degrees_up_vector_only(self, end_to_end):
        truth, est, study = end_to_end[(90.0, 0.0)]
        # The three nearest candidates tie at 45 degrees; the first in the study's order wins, as in the study.
        assert est.search_frame == (45.0, 0.0)
        assert angle(est.up_rfu, truth) < angle(est.pass1_up_rfu, truth)

    @pytest.mark.parametrize('t, d', [(45.0, 225.0), (81.0, -6.0), (90.0, 0.0)])
    def test_pass_one_alone_is_off_where_the_residual_is_large(self, end_to_end, t, d):
        truth, est, _ = end_to_end[(t, d)]
        assert angle(est.pass1_up_rfu, truth) > 1.0
        assert angle(est.up_rfu, truth) < angle(est.pass1_up_rfu, truth)


# ---------------------------------------------------------------------------------------------------------------------
# Frame selection, scripted
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.usefixtures('no_pixels')
class TestFrameSelection:

    def run(self, frame_sigmas, pass2=None):
        script = [call_with_sigmas(s) for s in frame_sigmas] + [pass2 or level_call()]
        fake = Scripted(script)
        est = it.estimate_tilt(small_pano(), fake)
        assert fake.calls == 10
        return est

    def test_the_lowest_mean_per_view_sigma_wins(self):
        sig = [[9.0] * 4] * 9
        sig[6] = [3.0] * 4
        est = self.run(sig)
        assert est.search_frame == it.CANDIDATE_FRAMES[6]
        assert est.frame_scores[6] == pytest.approx(3.0, abs=1e-12)
        assert np.allclose(est.pass1_up_rfu, it.candidate_frame(*it.CANDIDATE_FRAMES[6]) @ it.LEVEL_UP_RFU,
                           atol=1e-12)

    def test_the_mean_per_view_sigma_not_the_combined_sigma(self):
        # Frame 2: three confident views and one lost (mean 8.25, combined about 0.58); frame 7: four at 5 (mean 5,
        # combined 2.5). The study scores by the mean.
        sig = [[20.0] * 4] * 9
        sig[2] = [1.0, 1.0, 1.0, 30.0]
        sig[7] = [5.0] * 4
        assert self.run(sig).search_frame == it.CANDIDATE_FRAMES[7]

    def test_a_tie_goes_to_the_first_frame(self):
        sig = [[9.0] * 4] * 9
        sig[3] = sig[8] = [2.0] * 4
        assert self.run(sig).search_frame == it.CANDIDATE_FRAMES[3]

    def test_the_final_up_is_pass_two_in_the_levelled_frame(self):
        sig = [[9.0] * 4] * 9
        sig[1] = [1.0] * 4                                       # (45, 0)
        # Each view's up leans toward its own forward, by a different angle (1.1 to 5.7 deg). With one angle for all
        # four the summed angles tie, the 6 degree rejection keeps the medoid alone, and which view that is falls to
        # the last bit: it differed on Apple silicon.
        leans = [Study.unit([0.0, -math.cos(a), math.sin(a)]) for a in (0.1, 0.02, 0.05, 0.03)]
        est = self.run(sig, pass2=(leans, [0.01] * 4, [0.01] * 4))
        G = it.rotation_taking(it.LEVEL_UP_RFU, np.array(est.pass1_up_rfu))
        views = [G @ it.camera_up_to_rfu(lean, y) for lean, y in zip(leans, it.VIEW_YAWS)]
        want, s, n = it.combine_ups(views, [math.degrees(0.01)] * 4)
        assert n == 4
        assert angle(want, est.pass1_up_rfu) > 0.5               # so an answer that ignores pass 2 fails below
        assert np.allclose(est.up_rfu, want, atol=1e-12)
        assert est.sigma_deg == pytest.approx(s, abs=1e-12) and est.views_used == n

    def test_the_estimate_records_the_pass_one_result_and_every_score(self):
        sig = [[float(i + 2)] * 4 for i in range(9)]
        est = self.run(sig)
        assert est.frame_scores == pytest.approx(tuple(float(i + 2) for i in range(9)))
        assert est.pass1_views_used == 4
        assert est.pass1_sigma_deg == pytest.approx(1.0, abs=1e-12)     # four views at 2 degrees
        assert est.model is None


# ---------------------------------------------------------------------------------------------------------------------
# 8. One reduction per pano, at the package's factor
# ---------------------------------------------------------------------------------------------------------------------

class TestReduction:

    @pytest.mark.parametrize('width, k', [(2048, 1), (5760, 3), (13312, 8), (16384, 10)])
    def test_the_factor_and_one_box_reduce(self, monkeypatch, width, k):
        seen = []
        real = geometry.box_reduce

        def spy(pano, kk):
            seen.append((pano.shape, kk))
            return real(pano, kk)

        monkeypatch.setattr(geometry, 'box_reduce', spy)
        rendered = []

        def render_spy(pano, view, tilt=None, antialias=True):
            rendered.append(pano.shape)
            return np.zeros((view.height, view.width, 3), np.uint8)

        monkeypatch.setattr(geometry, 'render_view', render_spy)
        pano = small_pano(width, height=4 * k)
        est = it.estimate_tilt(pano, Scripted([level_call()] * 10))
        assert seen == [(pano.shape, k)]
        assert it.reduction_factor(width) == k == est.reduction_factor
        assert k == geometry.View(0.0, 0.0, 90.0, 512, 512).reduction_factor(width)
        assert len(rendered) == 40 and set(rendered) == {(4, width // k, 3)}


# ---------------------------------------------------------------------------------------------------------------------
# 9. What a failed model call means (J4, provisional)
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.usefixtures('no_pixels')
class TestFailures:

    def frames_then(self, pass2, frames=None):
        return (frames or [level_call(2.0)] * 9) + [pass2]

    def test_a_zero_sigma_is_a_failed_view_not_a_certain_one(self):
        odd = Study.unit([0.5, -0.8, 0.0])                    # a wild view claiming certainty
        pass2 = ([odd] + [LEVEL_CAM] * 3, [0.0, 0.01, 0.01, 0.01], [0.0, 0.01, 0.01, 0.01])
        est = it.estimate_tilt(small_pano(), Scripted(self.frames_then(pass2)))
        # Weight 1 / 90**2 against 3 / 0.573**2: it moves the mean by about 4e-4 degrees. The study gave it the
        # 0.1 degree floor, weight 100, and would have followed it about 30 degrees.
        assert angle(est.up_rfu, it.LEVEL_UP_RFU) < 0.01
        assert est.failures['zero_sigma'] == 1

    def test_a_zero_sigma_counts_as_ninety_in_the_frame_score(self):
        frames = [level_call(2.0)] * 9
        frames[0] = (([LEVEL_CAM] * 4), [0.0, math.radians(1)] + [math.radians(1)] * 2,
                     [0.0, math.radians(1)] + [math.radians(1)] * 2)
        est = it.estimate_tilt(small_pano(), Scripted(frames + [level_call()]))
        assert est.frame_scores[0] == pytest.approx((90.0 + 3 * 1.0) / 4, abs=1e-12)
        assert est.search_frame == it.CANDIDATE_FRAMES[1]

    def test_a_non_finite_sigma_is_ninety_as_in_the_study(self):
        frames = [level_call(2.0)] * 9
        frames[4] = ([LEVEL_CAM] * 4, [float('nan')] + [math.radians(1)] * 3, [0.1] + [math.radians(1)] * 3)
        est = it.estimate_tilt(small_pano(), Scripted(frames + [level_call()]))
        assert est.frame_scores[4] == pytest.approx((90.0 + 3.0) / 4, abs=1e-12)
        assert est.failures['nonfinite_sigma'] == 1

    def test_a_nan_up_drops_that_view(self):
        odd = np.array([float('nan'), -1.0, 0.0])
        pass2 = ([odd] + [LEVEL_CAM] * 3, [0.01] * 4, [0.01] * 4)
        est = it.estimate_tilt(small_pano(), Scripted(self.frames_then(pass2)))
        assert est.views_used == 3 and est.failures['nonfinite_up'] == 1
        assert np.isfinite(est.up_rfu).all()

    def test_a_frame_whose_call_raises_is_dropped(self):
        frames = [level_call(5.0)] * 9
        frames[0] = RuntimeError('singular')
        frames[3] = call_with_sigmas([1.0] * 4)
        est = it.estimate_tilt(small_pano(), Scripted(frames + [level_call()]))
        assert est.frame_scores[0] is None and est.failures['frame_raised'] == 1
        assert est.search_frame == it.CANDIDATE_FRAMES[3]

    def test_a_frame_with_no_finite_up_is_dropped(self):
        frames = [level_call(5.0)] * 9
        frames[0] = ([np.full(3, np.nan)] * 4, [0.001] * 4, [0.001] * 4)
        est = it.estimate_tilt(small_pano(), Scripted(frames + [level_call()]))
        assert est.frame_scores[0] is None and est.failures['frame_empty'] == 1
        assert est.search_frame == it.CANDIDATE_FRAMES[1]

    def test_a_frame_whose_views_cancel_is_dropped(self):
        # Two opposite views, both inside the medoid's tolerance (sigma 70 degrees), and two with no up: the mean of
        # what is left is zero, so the frame has no estimate (frame_empty), and the next-best frame wins.
        s = math.radians(70.0)
        nan = np.full(3, np.nan)
        frames = [level_call(5.0)] * 9
        frames[0] = ([LEVEL_CAM, nan, -np.asarray(LEVEL_CAM, float), nan], [s] * 4, [s] * 4)
        est = it.estimate_tilt(small_pano(), Scripted(frames + [level_call()]))
        assert est.frame_scores[0] is None and est.failures['frame_empty'] == 1
        assert est.failures['nonfinite_up'] == 2 and est.search_frame == it.CANDIDATE_FRAMES[1]

    def test_every_frame_raising_carries_the_models_error(self):
        # Review 1 of PR 271, S2: a systematic fault (a tensor on the wrong device, out of memory, wrong shapes) used
        # to surface as a bare "no candidate frame" with no cause. The first frame's error is chained and named.
        errors = [RuntimeError('Expected all tensors to be on the same device')] + [MemoryError('later')] * 8
        with pytest.raises(it.TiltEstimationError) as e:
            it.estimate_tilt(small_pano(), Scripted(errors))
        assert e.value.__cause__ is errors[0]
        assert 'RuntimeError: Expected all tensors to be on the same device' in str(e.value)
        assert "'frame_raised': 9, 'frame_empty': 0" in str(e.value)     # how many frames, and how they failed

    def test_a_raised_error_is_named_over_an_earlier_empty_frame(self):
        # Review 2 of PR 271, G1: an empty first frame used to be the one named and chained, hiding the model's error
        # in the eight frames after it.
        nan = ([np.full(3, np.nan)] * 4, [0.01] * 4, [0.01] * 4)
        boom = RuntimeError('CUDA out of memory')
        with pytest.raises(it.TiltEstimationError, match='RuntimeError: CUDA out of memory') as e:
            it.estimate_tilt(small_pano(), Scripted([nan] + [boom] * 8))
        assert e.value.__cause__ is boom
        assert "'nonfinite_up': 4, 'frame_raised': 8, 'frame_empty': 1" in str(e.value)

    def test_the_first_raised_error_is_kept_even_if_it_is_falsy(self):
        # `first or e` replaced an exception whose __bool__ (or __len__) is false with a later one (review 2 nit).
        class Falsy(RuntimeError):
            def __bool__(self):
                return False
        first = Falsy('the first')
        with pytest.raises(it.TiltEstimationError, match='Falsy: the first') as e:
            it.estimate_tilt(small_pano(), Scripted([first] + [RuntimeError('later')] * 8))
        assert e.value.__cause__ is first

    @staticmethod
    def leaky_calibrate(script, fail_at):
        # A calibrate whose failing calls hold a large object (a GPU tensor, in life) as a local when they raise.
        # The weak references say whether anything still holds it; `held` lists the calls that began while one did
        # (recorded, not asserted: estimate_tilt would catch an assertion raised in here as a failed frame).
        inner, refs, held = Scripted(script), [], []

        class Big:
            pass

        def calibrate(views):
            i = inner.calls
            if i in fail_at:
                big = Big()
                refs.append(weakref.ref(big))
                inner.calls += 1
                raise RuntimeError('out of memory at call %d' % i)
            if any(r() is not None for r in refs):
                held.append(i)
            return inner(views)
        return calibrate, refs, held

    def test_a_failed_calls_locals_are_freed_at_once(self):
        # Review 2 of PR 271, G2: keeping the first error kept its traceback, which kept the failed call's frames
        # (and their GPU tensors) alive through every later frame and past the return, until a gc pass. With the
        # collector off, nothing may hold them once the next call starts, nor after the estimate returns.
        calibrate, refs, held = self.leaky_calibrate([None] + [level_call(2.0)] * 8 + [level_call()], fail_at={0})
        was = gc.isenabled()
        gc.disable()
        try:
            est = it.estimate_tilt(small_pano(), calibrate)
            assert est.failures['frame_raised'] == 1 and held == []
            assert len(refs) == 1 and refs[0]() is None
        finally:
            if was:
                gc.enable()

    def test_an_error_raised_while_handling_another_frees_both_calls_locals(self):
        # A model that catches its own error and raises another (as wrappers do) leaves the first in __context__,
        # whose traceback reaches frames the second's does not.
        refs, held, inner = [], [], Scripted([level_call(2.0)] * 8 + [level_call()])

        class Big:
            pass

        def deepest():
            big = Big()
            refs.append(weakref.ref(big))
            raise ValueError('inner')

        def calibrate(views):
            if any(r() is not None for r in refs):
                held.append(len(refs))
            if not refs:
                try:
                    deepest()
                except ValueError:
                    raise RuntimeError('wrapped')
            return inner(views)

        was = gc.isenabled()
        gc.disable()
        try:
            est = it.estimate_tilt(small_pano(), calibrate)
            assert est.failures['frame_raised'] == 1 and held == [] and refs[0]() is None
        finally:
            if was:
                gc.enable()

    def test_a_kept_error_does_not_hold_the_pano_past_the_return(self):
        # The kept error's traceback runs through estimate_tilt's own frame, and that frame holds the kept error:
        # a cycle that, with the collector off, would keep the frame's locals (the pano among them) after the return.
        calibrate, _, _ = self.leaky_calibrate([None] + [level_call(2.0)] * 8 + [level_call()], fail_at={0})
        pano = small_pano()
        ref = weakref.ref(pano)
        was = gc.isenabled()
        gc.disable()
        try:
            est = it.estimate_tilt(pano, calibrate)
            del pano
            assert est.failures['frame_raised'] == 1 and ref() is None
        finally:
            if was:
                gc.enable()

    def test_a_chained_error_does_not_hold_the_failed_calls_locals(self):
        calibrate, refs, held = self.leaky_calibrate([None] * 9, fail_at=set(range(9)))
        was = gc.isenabled()
        gc.disable()
        try:
            with pytest.raises(it.TiltEstimationError) as e:
                it.estimate_tilt(small_pano(), calibrate)
            assert isinstance(e.value.__cause__, RuntimeError)
            assert len(refs) == 9 and all(r() is None for r in refs)
        finally:
            if was:
                gc.enable()

    def test_the_pano_is_freed_once_the_error_is_dropped_when_every_frame_fails(self):
        # The closing check of PR 271: on the "no candidate frame" exit the kept errors stayed bound in estimate_tilt's
        # frame, so error -> traceback -> frame -> error was a cycle that held the caller's pano until a collection
        # (37 of 40 failing panos alive at once, 1,841 MB at 5760 wide). With the collector off, nothing may hold it
        # once the caller drops the error.
        calibrate, refs, _ = self.leaky_calibrate([None] * 9, fail_at=set(range(9)))
        pano = small_pano()
        ref = weakref.ref(pano)
        was = gc.isenabled()
        gc.disable()
        try:
            with pytest.raises(it.TiltEstimationError) as e:
                it.estimate_tilt(pano, calibrate)
            assert isinstance(e.value.__cause__, RuntimeError)      # still chained to the model's error
            del pano, e
            assert ref() is None
        finally:
            if was:
                gc.enable()

    def test_the_pano_is_freed_once_the_error_is_dropped_when_every_frame_is_empty(self):
        nan = ([np.full(3, np.nan)] * 4, [0.01] * 4, [0.01] * 4)
        pano = small_pano()
        ref = weakref.ref(pano)
        was = gc.isenabled()
        gc.disable()
        try:
            with pytest.raises(it.TiltEstimationError, match='no view of this frame') as e:
                it.estimate_tilt(pano, Scripted([nan] * 9))
            del pano, e
            assert ref() is None
        finally:
            if was:
                gc.enable()

    def test_the_pano_is_freed_once_a_pass_2_error_is_dropped(self):
        # The pass-2 exit raises from inside its handler, whose name Python unbinds on the way out: no cycle there.
        # The model raises a fresh error, as a real one does: Scripted keeps the instances it raises, and an error
        # kept by the calibrate (which estimate_tilt's frame holds) makes a cycle of its own.
        inner = Scripted([level_call(2.0)] * 9)

        def calibrate(views):
            if inner.calls == 9:
                raise RuntimeError('pass 2 fault')
            return inner(views)

        pano = small_pano()
        ref = weakref.ref(pano)
        was = gc.isenabled()
        gc.disable()
        try:
            with pytest.raises(it.TiltEstimationError, match='pass 2') as e:
                it.estimate_tilt(pano, calibrate)
            del pano, e
            assert ref() is None
        finally:
            if was:
                gc.enable()

    def test_wrong_shapes_in_every_frame_are_named(self):
        bad = (np.zeros((3, 3)), np.ones(4), np.ones(4))
        with pytest.raises(it.TiltEstimationError, match='ValueError: calibrate returned shapes') as e:
            it.estimate_tilt(small_pano(), Scripted([bad] * 9))
        assert isinstance(e.value.__cause__, ValueError)

    def test_every_frame_empty_is_an_error_naming_why(self):
        nan = ([np.full(3, np.nan)] * 4, [0.01] * 4, [0.01] * 4)
        with pytest.raises(it.TiltEstimationError, match='no view of this frame has a finite up'):
            it.estimate_tilt(small_pano(), Scripted([nan] * 9))

    def test_a_dropped_views_sigma_still_counts_in_the_frame_score(self):
        # J4: a view with no usable up is left out of the combination, but its sigma stays in the frame's score. Here
        # frame 0's one NaN-up view reports 0.1 degrees: counted, frame 0 scores (0.1 + 3 x 3) / 4 = 2.275 and beats
        # frame 1's 2.5; left out, it would score 3.0 and lose.
        frames = [level_call(5.0)] * 9
        frames[0] = call_with_sigmas([0.1, 3.0, 3.0, 3.0], ups=[np.full(3, np.nan)] + [LEVEL_CAM] * 3)
        frames[1] = call_with_sigmas([2.5] * 4)
        est = it.estimate_tilt(small_pano(), Scripted(frames + [level_call()]))
        assert est.frame_scores[0] == pytest.approx(2.275, abs=1e-9)
        assert est.search_frame == it.CANDIDATE_FRAMES[0] and est.pass1_views_used == 3

    def test_a_zero_up_drops_that_view(self):
        pass2 = ([np.zeros(3)] + [LEVEL_CAM] * 3, [0.01] * 4, [0.01] * 4)
        est = it.estimate_tilt(small_pano(), Scripted(self.frames_then(pass2)))
        assert est.views_used == 3 and est.failures['nonfinite_up'] == 1
        assert np.isfinite(est.up_rfu).all()

    def test_every_frame_raising_is_an_error(self):
        with pytest.raises(it.TiltEstimationError, match='no candidate frame'):
            it.estimate_tilt(small_pano(), Scripted([RuntimeError('x')] * 9))

    def test_a_raise_in_pass_two_is_an_error(self):
        fake = Scripted(self.frames_then(RuntimeError('singular')))
        with pytest.raises(it.TiltEstimationError, match='pass 2') as e:
            it.estimate_tilt(small_pano(), fake)
        assert isinstance(e.value.__cause__, RuntimeError)

    def test_an_empty_pass_two_is_an_error(self):
        with pytest.raises(it.TiltEstimationError, match='pass 2'):
            it.estimate_tilt(small_pano(), Scripted(self.frames_then(([np.full(3, np.nan)] * 4, [0.1] * 4,
                                                                        [0.1] * 4))))

    def test_the_error_is_a_runtime_error(self):
        assert issubclass(it.TiltEstimationError, RuntimeError)

    def test_an_estimate_pickles(self):
        # PR B's sweep may hand estimates between processes; failures and model stay plain dicts for that.
        import pickle
        est = it.estimate_tilt(small_pano(), Scripted([level_call()] * 10), model={'k': 'v'})
        assert pickle.loads(pickle.dumps(est)) == est

    def test_a_clean_run_counts_nothing(self):
        est = it.estimate_tilt(small_pano(), Scripted([level_call()] * 10))
        assert est.failures == {'zero_sigma': 0, 'nonfinite_sigma': 0, 'nonfinite_up': 0, 'frame_raised': 0,
                                'frame_empty': 0}

    @pytest.mark.parametrize('bad', [np.zeros((8, 16), np.uint8), np.zeros((8, 16, 3), np.float32),
                                     np.zeros((8, 16, 4), np.uint8), [[1, 2, 3]]])
    def test_refuses_what_is_not_an_rgb_uint8_pano(self, bad):
        with pytest.raises(ValueError):
            it.estimate_tilt(bad, Scripted([]))

    @pytest.mark.parametrize('shape', [(0, 0, 3), (0, 2048, 3), (1024, 0, 3)])
    def test_refuses_an_empty_pano(self, shape):
        with pytest.raises(ValueError, match='pano must be'):
            it.estimate_tilt(np.zeros(shape, np.uint8), Scripted([]))

    @pytest.mark.parametrize('bad', [lambda v: (np.zeros((3, 3)), np.ones(4), np.ones(4)),
                                     lambda v: (np.zeros((4, 3)), np.ones(3), np.ones(4))])
    def test_a_calibrate_returning_the_wrong_shapes_fails_the_frame(self, bad):
        with pytest.raises(it.TiltEstimationError):
            it.estimate_tilt(small_pano(), bad)


# ---------------------------------------------------------------------------------------------------------------------
# 10. Import hygiene; the golden file
# ---------------------------------------------------------------------------------------------------------------------

HYGIENE_SCRIPT = '''
import sys
sys.path.insert(0, sys.argv[1])
import sidewalk_panorama_tools
assert 'sidewalk_panorama_tools.image_tilt' not in sys.modules
import sidewalk_panorama_tools.image_tilt
heavy = sorted(m for m in sys.modules if m.split('.')[0] in ('torch', 'cv2', 'torchvision', 'kornia', 'geocalib'))
assert not heavy, heavy
'''


def test_importing_the_module_loads_no_heavy_dependency():
    r = subprocess.run([sys.executable, '-c', HYGIENE_SCRIPT, REPO_ROOT], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_the_pass_two_frame_of_an_upside_down_estimate_is_a_half_turn():
    # rotation_taking's antipodal branch: pass 1 can return straight down (the past-90 runs in the report came close),
    # and the pass-2 frame must still be a proper rotation taking level there, as the study's is.
    down = -it.LEVEL_UP_RFU
    G = it.rotation_taking(it.LEVEL_UP_RFU, down)
    assert np.allclose(G @ it.LEVEL_UP_RFU, down, atol=1e-12)
    assert np.allclose(G @ G.T, np.eye(3), atol=1e-12) and np.linalg.det(G) == pytest.approx(1.0)
    S = Study.rotation_taking(Study.LEVEL_UP, -Study.LEVEL_UP)
    assert np.allclose(RDF_TO_RFU @ S @ RDF_TO_RFU.T @ it.LEVEL_UP_RFU, down, atol=1e-12)
    for a in ([1.0, 0, 0], [0.3, 0.2, 0.9]):                  # both arms of the perpendicular choice
        a = np.asarray(a) / np.linalg.norm(a)
        assert np.allclose(it.rotation_taking(a, -a) @ a, -a, atol=1e-12)
        assert np.allclose(it.rotation_taking(a, -a), Study.rotation_taking(a, -a), atol=1e-15)


def test_without_torch_the_estimator_names_the_install(monkeypatch):
    monkeypatch.setitem(sys.modules, 'torch', None)          # import torch raises ImportError
    with pytest.raises(ImportError) as e:
        it.TiltEstimator(checkpoint='unused')
    assert '[tilt]' in str(e.value) and it.GEOCALIB_INSTALL in str(e.value) and 'opencv' in str(e.value).lower()


def test_the_pins():
    assert it.GEOCALIB_COMMIT == '1dedb29f94fc11b896c5f572005978aeebccd67f'
    assert it.WEIGHTS_URL == 'https://github.com/cvg/GeoCalib/releases/download/v1.0/geocalib-pinhole.tar'
    assert it.WEIGHTS_SIZE == 116074121
    assert it.WEIGHTS_SHA256 == '86d6aeacd8bbd974c59ce39f61854e00d36911c732ad89be471476fd708722ac'
    assert it.STUDY_COMMIT == STUDY_COMMIT
    assert it.MIN_TORCH == (2, 6)


def test_there_is_no_threshold():
    # 8 versus 10 degrees waits for a larger tilted sample (the plan): no constant, no helper.
    names = [n.lower() for n in dir(it)]
    assert not [n for n in names if 'threshold' in n or n.startswith('is_tilted')]


def test_python_3_9_grammar():
    import ast
    with open(it.__file__, encoding='utf-8') as f:
        ast.parse(f.read(), feature_version=(3, 9))


# ---------------------------------------------------------------------------------------------------------------------
# 5. Replay against the study; 10. the golden file; 6. the renderer
# ---------------------------------------------------------------------------------------------------------------------

def load_golden():
    with open(GOLDEN, encoding='utf-8') as f:
        return json.load(f)


def load_capture_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location('image_tilt_capture', os.path.join(FIXTURES, 'capture.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GOLDEN_CASES = ('base', 't10-d90', 't45-d225', 't81-d-6', 't90-d0')


def replay(calls):
    return Scripted([(c['vec3d'], c['roll_uncertainty'], c['pitch_uncertainty']) for c in calls])


@pytest.mark.usefixtures('no_pixels')
class TestReplay:
    """Test 5: GeoCalib's own outputs, recorded call by call while the study ran, replayed through the port. Everything
    but the renderer and the model is held to the study itself."""

    @pytest.mark.parametrize('name', GOLDEN_CASES)
    def test_the_port_reproduces_the_study_from_its_own_model_calls(self, name):
        g = load_golden()
        s = g['cases'][name]['study']
        fake = replay(s['calls'])
        est = it.estimate_tilt(small_pano(), fake)
        tol = g['replay_tolerance']
        assert fake.calls == 10
        assert est.search_frame == tuple(s['search_frame']) == it.CANDIDATE_FRAMES[s['frame_index']]
        assert np.allclose(est.frame_scores, s['frame_scores'], rtol=0, atol=tol)
        assert np.allclose(est.pass1_up_rfu, s['pass1_up_rfu'], rtol=0, atol=tol)
        assert est.pass1_sigma_deg == pytest.approx(s['pass1_sigma_deg'], abs=tol)
        assert est.pass1_views_used == s['pass1_views_used']
        assert np.allclose(est.up_rfu, s['up_rfu'], rtol=0, atol=tol)
        assert est.sigma_deg == pytest.approx(s['sigma_deg'], abs=tol)
        assert est.views_used == s['views_used']


class TestGoldenFile:
    """Test 10: the golden file's provenance and internal consistency, without the checkpoint."""

    def test_provenance(self):
        p = load_golden()['provenance']
        assert p['study_commit'] == it.STUDY_COMMIT
        assert p['geocalib_commit'] == it.GEOCALIB_COMMIT
        assert (p['weights_size'], p['weights_sha256']) == (it.WEIGHTS_SIZE, it.WEIGHTS_SHA256)
        assert p['torch'] and p['captured'] and p['device'] == 'cuda' and p['gpu']

    def test_the_cases(self):
        g = load_golden()
        assert tuple(g['cases']) == GOLDEN_CASES
        for name, c in g['cases'].items():
            assert np.allclose(c['nominal_up_rfu'], it.up_from_tilt(c['tilt_deg'], c['direction_deg']), atol=1e-15)
            assert c['shape'] == [1024, 2048, 3] and c['png'] == 'equirect-%s.png' % name

    def test_the_committed_base_is_the_captured_array(self):
        # Only the base PNG is committed (#270, fixture decision (b)); the rotations are rebuilt from it, and the opt-in
        # test checks each rebuild against its golden sha256 (byte for byte on the capture machine under two numpy /
        # Pillow versions; other platforms unchecked, so it is not asserted here, where trig rounding may differ).
        capture = load_capture_module()
        assert os.path.exists(os.path.join(FIXTURES, 'equirect-base.png'))
        base = capture.case_arrays(['base'])['base']
        assert capture.array_sha256(base) == load_golden()['cases']['base']['array_sha256']

    @pytest.mark.parametrize('name', GOLDEN_CASES)
    def test_each_case_is_consistent_with_its_own_calls(self, name):
        s = load_golden()['cases'][name]['study']
        assert len(s['calls']) == 10
        scores = []
        for c in s['calls'][:9]:
            sig = [math.degrees(math.sqrt((r ** 2 + q ** 2) / 2)) for r, q in zip(c['roll_uncertainty'],
                                                                                 c['pitch_uncertainty'])]
            scores.append(float(np.mean([x if math.isfinite(x) else 90.0 for x in sig])))
        assert scores == pytest.approx(s['frame_scores'], abs=1e-12)
        assert s['frame_index'] == int(np.argmin(scores)) and s['search_frame'] == list(it.CANDIDATE_FRAMES[
            s['frame_index']])
        ordered = sorted(scores)
        assert s['near_tie'] == ((ordered[1] - ordered[0]) / ordered[0] < 0.05)
        assert np.linalg.norm(s['up_rfu']) == pytest.approx(1.0, abs=1e-12)
        assert np.allclose(s['up_rfu'], RDF_TO_RFU @ np.asarray(s['up_study_frame']), atol=0)

    @pytest.mark.parametrize('name', GOLDEN_CASES)
    def test_the_transcription_is_the_study(self, name):
        # The transcribed Study above, replaying the same calls in the study's own frame, lands on the real study's
        # numbers: the transcription that tests 1, 4 and 7 compare against is faithful.
        s = load_golden()['cases'][name]['study']
        calls = iter(s['calls'])

        def calibrate(M):
            c = next(calls)
            return np.array(c['vec3d']), np.array(c['roll_uncertainty']), np.array(c['pitch_uncertainty'])

        r = Study.run(calibrate)
        # Bit for bit on the capture machine (Windows); on CI's Linux numpy the last bits differ on three cases (#270
        # PR, first CI run), so the bound is 1e-12, a thousand times tighter than test 5's.
        assert np.allclose(r['up'], s['up_study_frame'], rtol=0, atol=1e-12)
        assert r['frame_index'] == s['frame_index']
        assert np.allclose(r['scores'], s['frame_scores'], rtol=0, atol=1e-12)

    def test_the_tolerance_is_twice_the_largest_spread_and_at_most_half_a_degree(self):
        g = load_golden()
        asserted = [n for n, c in g['cases'].items() if not c['study']['near_tie']]
        largest = max(v['angle_deg'] for n in asserted for v in g['spreads'][n].values())
        assert g['largest_spread_deg'] == largest and g['tolerance_deg'] == 2 * largest
        assert g['tolerance_deg'] <= 0.5
        for n in asserted:
            assert set(g['spreads'][n]) == {'repeat_gpu', 'cpu_vs_gpu', 'perturbed_1_grey'}

    def test_no_failure_path_fired_on_the_golden_cases(self):
        # If one had, the port (J4) and the study would part company by design, and test 5 could not hold at 1e-9.
        for name, c in load_golden()['cases'].items():
            assert c['study']['failures'] == {'zero_sigma': 0, 'nonfinite_sigma': 0, 'nonfinite_up': 0}, name


def study_maps(eq, M_rdf, yaw):
    """The study's PanoSource.view at heading ``yaw`` in frame ``M_rdf``, transcribed up to its sampler: the source
    pixel each view pixel reads, (mx, my), float64."""
    h, w = eq.shape[:2]
    f = (512 / 2) / math.tan(math.radians(90.0) / 2)
    c = np.arange(512) + 0.5 - 512 / 2
    xx, yy = np.meshgrid(c, c)
    b = np.stack([xx, yy, np.full_like(xx, f)], axis=-1) @ (M_rdf @ Study.view_matrix(yaw)).T
    lon = np.arctan2(b[..., 0], b[..., 2])
    lat = np.arctan2(-b[..., 1], np.hypot(b[..., 0], b[..., 2]))
    mx = np.mod((lon / (2 * np.pi) + 0.5) * w - 0.5, w)
    my = np.clip((0.5 - lat / np.pi) * h - 0.5, 0, h - 1)
    return mx, my


def exact_bilinear(eq, mx, my):
    """Bilinear sampling in float64, with the study's one wrapped column (its eq_pad)."""
    pad = np.concatenate([eq, eq[:, :1]], axis=1).astype(float)
    pad = np.concatenate([pad, pad[-1:]], axis=0)       # my is clipped to h - 1, where this row has weight 0
    x0, y0 = np.floor(mx).astype(int), np.floor(my).astype(int)
    fx, fy = (mx - x0)[..., None], (my - y0)[..., None]
    return (pad[y0, x0] * (1 - fx) * (1 - fy) + pad[y0, x0 + 1] * fx * (1 - fy)
            + pad[y0 + 1, x0] * (1 - fx) * fy + pad[y0 + 1, x0 + 1] * fx * fy)


RENDER_FRAMES = [(0, 0), (45, 90), (90, 225), (81, 354)]


@pytest.mark.parametrize('t, d', RENDER_FRAMES)
def test_the_renderer_samples_the_studys_pixels(t, d):
    """Test 6: geometry.render_view, as render_views calls it, reads the same source point for every view pixel as the
    study's sampler, on the committed 2048-wide base in four frames: it equals exact bilinear sampling of the study's
    own map to within rounding to uint8 (measured 0.500026 at worst)."""
    eq = load_capture_module().case_arrays(['base'])['base']
    ours = it.render_views(eq, it.candidate_frame(t, d)).astype(float)
    C_rdf = Study.rotation_taking(Study.LEVEL_UP, Study.up_from_tilt(t, d))
    for k, yaw in enumerate(Study.VIEW_YAWS):
        diff = np.abs(ours[k] - exact_bilinear(eq, *study_maps(eq, C_rdf, yaw)))
        assert diff.max() <= 0.501, (t, d, yaw, float(diff.max()))  # rounding, plus float noise in the map


def cv2_remap_bounds(version):
    """(max, mean) grey levels by which the study's cv2.remap may differ from render_view, by OpenCV major version.
    Measured on these 16 views: OpenCV 5.1.0 (the study's and the capture's) at most 1, mean at most 2.3e-4, and
    within 0.507 of exact sampling; OpenCV 4.12.0 (CI's pin) at most 5, mean 0.012 to 0.102, and 4.81 off exact
    sampling, its fixed-point bilinear weights (review 1 of PR 271, S1)."""
    return (1, 0.001) if int(version.split('.')[0]) >= 5 else (5, 0.11)


def test_the_bounds_follow_the_opencv_version():
    assert cv2_remap_bounds('5.1.0') == (1, 0.001) and cv2_remap_bounds('4.12.0') == (5, 0.11)


@pytest.mark.parametrize('t, d', RENDER_FRAMES)
def test_the_renderer_against_the_studys_cv2_remap(t, d):
    """The study sampled with cv2.remap. Under OpenCV 5 (the study's own, and the capture's) render_view is within one
    grey level of it, the plan's bound; OpenCV 4's remap departs from exact sampling by up to 4.8 levels on sharp
    edges, so there the bound is the measured 5 (cv2_remap_bounds). The port's renderer is the exact one either way
    (the test above)."""
    cv2 = pytest.importorskip('cv2')
    most, mean = cv2_remap_bounds(cv2.__version__)
    eq = load_capture_module().case_arrays(['base'])['base']
    ours = it.render_views(eq, it.candidate_frame(t, d)).astype(int)
    C_rdf = Study.rotation_taking(Study.LEVEL_UP, Study.up_from_tilt(t, d))
    eq_pad = np.concatenate([eq, eq[:, :1]], axis=1)
    for k, yaw in enumerate(Study.VIEW_YAWS):
        mx, my = study_maps(eq, C_rdf, yaw)
        theirs = cv2.remap(eq_pad, mx.astype(np.float32), my.astype(np.float32), cv2.INTER_LINEAR).astype(int)
        diff = np.abs(ours[k] - theirs)
        assert diff.max() <= most and diff.mean() <= mean, (cv2.__version__, t, d, yaw, int(diff.max()),
                                                            float(diff.mean()))


# ---------------------------------------------------------------------------------------------------------------------
# The real model against the study (opt-in)
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.skipif(not os.environ.get('SIDEWALK_LIVE_TILT_TESTS'),
                    reason='opt-in: SIDEWALK_LIVE_TILT_TESTS=1, with torch, GeoCalib at the pinned commit and the '
                           'weights (SIDEWALK_TILT_CHECKPOINT, or a warm cache)')
def test_the_real_model_reproduces_the_studys_estimates():
    capture = load_capture_module()
    g = load_golden()
    checkpoint = os.environ.get('SIDEWALK_TILT_CHECKPOINT')
    estimator = it.TiltEstimator(checkpoint=checkpoint) if checkpoint else it.TiltEstimator()
    names = [n for n, c in g['cases'].items() if not c['study']['near_tie']]
    arrays = capture.case_arrays(names)
    for n in names:
        assert capture.array_sha256(arrays[n]) == g['cases'][n]['array_sha256'], n
    result = capture.measure_port(estimator, arrays, g['cases'])
    for n in names:
        assert result[n]['same_frame'], (n, result[n])
        assert result[n]['angle_deg'] <= g['tolerance_deg'], (n, result[n]['angle_deg'], g['tolerance_deg'])


# ---------------------------------------------------------------------------------------------------------------------
# CI holds the tests in place
# ---------------------------------------------------------------------------------------------------------------------

def _workflow(name):
    with open(os.path.join(REPO_ROOT, '.github', 'workflows', name), encoding='utf-8') as f:
        return f.read()


def test_the_package_job_runs_both_files_at_its_python_floor():
    runs = [line for line in _workflow('tests.yml').splitlines() if line.strip().startswith('- run: python -m pytest')]
    assert any('tests/test_image_tilt.py' in line and 'tests/test_image_tilt_torch.py' in line for line in runs), runs


def test_the_wheel_step_checks_the_base_install():
    text = _workflow('tests.yml')
    assert 'import sidewalk_panorama_tools.image_tilt as itl' in text and 'itl.TiltEstimator()' in text


def test_the_weekly_job_requires_geocalib_at_the_pin():
    text = _workflow('tests-latest.yml')
    assert 'pip install --no-deps "geocalib @ git+https://github.com/cvg/GeoCalib@%s"' % it.GEOCALIB_COMMIT in text
    assert "SIDEWALK_REQUIRE_GEOCALIB: '1'" in text
    assert it.GEOCALIB_INSTALL == 'pip install --no-deps "geocalib @ git+https://github.com/cvg/GeoCalib@%s"' % (
        it.GEOCALIB_COMMIT)
