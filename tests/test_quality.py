"""Calibration quality rules (STEP 4): deadband, plateaus, stale frames, symmetrisation."""
import unittest

import calibrate as c
import simcam as s
from tests.test_calibrate import run_sim


def recs(axis, data, phase='main'):
    """data: {(direction, step): [fov, ...]} -> list of Rec."""
    out = []
    for (d, step), values in data.items():
        for i, v in enumerate(values):
            out.append(c.Rec(phase, axis, d, step, i, fov=v))
    return out


def tapo_c500_tilt():
    """Field data from examples/tapo-c500-NOTES.md: tilt is inverted (+generic moves down); steps <= 0.05
    all moved about 0.016 FOV and were not repeatable (sometimes not at all); steps >= 0.1 are tight."""
    data = {}
    for step in (0.015, 0.02, 0.05):
        data[(1, step)] = [-0.0162, -0.0041]
        data[(-1, step)] = [0.0165, 0.0050]
    data[(1, 0.1)] = [-0.0853, -0.0860]
    data[(-1, 0.1)] = [0.0850, 0.0857]
    data[(1, 0.2)] = [-0.2871, -0.2860]
    data[(-1, 0.2)] = [0.2875, 0.2866]
    data[(1, 0.3)] = [-0.5018, -0.5030]
    data[(-1, 0.3)] = [0.5010, 0.5025]
    return recs('tilt', data)


class DeadbandRuleTests(unittest.TestCase):
    def test_c500_tilt_excludes_unreliable_region(self):
        b = c.build_axis('tilt', tapo_c500_tilt())
        self.assertTrue(b['ok'])
        cfg = b['config']
        self.assertEqual(cfg['minimum_step'], 0.1)
        self.assertAlmostEqual(cfg['deadband'], 0.0860, delta=0.001)
        self.assertTrue(b['inverted'])
        for x, y in cfg['table']:
            self.assertTrue(y == 0 or abs(y) >= 0.1, (x, y))
        xs = [x for x, _ in cfg['table']]
        self.assertEqual(xs, sorted(xs))

    def test_no_reliable_step_means_axis_not_emitted(self):
        data = {(d, st): [d * 0.02, d * 0.005] for st in (0.02, 0.05) for d in (1, -1)}
        b = c.build_axis('tilt', recs('tilt', data))
        self.assertFalse(b['ok'])
        self.assertTrue(any('reliably' in n for n in b['notes']))

    def test_one_direction_only_is_not_reliable(self):
        data = {(1, 0.1): [0.08, 0.081], (1, 0.2): [0.2, 0.2]}
        self.assertFalse(c.build_axis('pan', recs('pan', data))['ok'])

    def test_single_repeat_is_not_reliable(self):
        data = {(1, 0.1): [0.08], (-1, 0.1): [-0.08]}
        self.assertFalse(c.build_axis('pan', recs('pan', data))['ok'])

    def test_wrong_sign_repeat_is_not_reliable(self):
        data = {(1, 0.1): [0.08, -0.08], (-1, 0.1): [-0.08, -0.081]}
        self.assertFalse(c.build_axis('pan', recs('pan', data))['ok'])


class PlateauTests(unittest.TestCase):
    def test_collapse_keeps_smallest_step_of_a_plateau(self):
        out = c.collapse_plateau({0.015: 0.0162, 0.02: 0.0163, 0.05: 0.0165, 0.1: 0.0853})
        self.assertEqual(sorted(out), [0.015, 0.1])

    def test_plateau_gives_no_unequal_duplicate_points(self):
        data = {}
        for st, m in ((0.015, 0.0162), (0.02, 0.0165), (0.05, 0.0165), (0.1, 0.0853), (0.2, 0.2871)):
            data[(1, st)] = [m, m * 1.01]
            data[(-1, st)] = [-m, -m * 1.01]
        b = c.build_axis('pan', recs('pan', data))
        pos = [x for x, _ in b['config']['table'] if x > 0]
        self.assertEqual(len(pos), len({round(x, 3) for x in pos}))
        self.assertLess(sum(1 for x in pos if x < 0.03), 2)


class SymmetrisationTests(unittest.TestCase):
    def test_symmetric_points_need_support_on_both_sides(self):
        data = {(1, 0.1): [0.08, 0.081], (-1, 0.1): [-0.08, -0.081], (1, 0.2): [0.2, 0.2]}
        b = c.build_axis('pan', recs('pan', data))
        self.assertTrue(b['ok'])
        self.assertTrue(all(abs(y) <= 0.1 for _, y in b['config']['table']))


class FrameTimingTests(unittest.TestCase):
    def test_delayed_frames_with_capture_stamps_still_measure_correctly(self):
        r = run_sim(None, s.SimConfig(frame_delay=0.7), steps=(0.05, 0.2), repeats=2)
        self.assertIsNone(r.err)
        ok = [x for x in r.cal.recs if x.status == 'ok']
        self.assertTrue(ok)
        for x in ok:
            self.assertGreaterEqual(x.onset, 0.0)

    def test_frames_that_never_refresh_are_reported_as_no_fresh_frame(self):
        clock = c.VirtualClock()
        old = s.SimCamera(s.SimConfig(), clock).render()
        cal = c.Calibrator(None, c.CallableSource(lambda: old, stamp=lambda: clock.now() - 100.0),
                           c.Options(), clock)
        res = cal.wait_settle(clock.now(), c.small_gray(old), sample_status=False)
        self.assertEqual(res.state, 'no_fresh_frame')
        self.assertTrue(res.timed_out)

    def test_still_camera_is_no_onset_not_unsettled(self):
        clock = c.VirtualClock()
        img = s.SimCamera(s.SimConfig(), clock).render()
        cal = c.Calibrator(None, c.CallableSource(lambda: img, stamp=lambda: clock.now()), c.Options(), clock)
        res = cal.wait_settle(clock.now(), c.small_gray(img), sample_status=False)
        self.assertEqual(res.state, 'no_onset')
        self.assertFalse(res.timed_out)


class ContinuousFitTests(unittest.TestCase):
    def _cal(self, pts):
        cal = c.Calibrator(None, None, c.Options(), c.VirtualClock())
        cal.cont_points['pan'] = pts
        return cal.fit_continuous().get('pan')

    @staticmethod
    def _points(rate=0.05, offset=0.3, noise=0.0, sign=1, dirs=(1, -1)):
        pts = []
        for d in dirs:
            for T in (0.5, 1.0, 1.5):
                for rep in range(2):
                    jitter = noise * (1 if rep else -1)
                    pts.append((T, sign * (rate * (T - offset) + jitter), d))
        return pts

    def test_clean_fit_is_accepted_per_direction(self):
        fit = self._cal(self._points())
        self.assertAlmostEqual(fit['rate'], 0.05, delta=0.002)
        self.assertAlmostEqual(fit['latency'], 0.3, delta=0.03)
        self.assertEqual(len(fit['direction_fits']), 2)

    def test_inverted_axis_gets_negative_sign(self):
        self.assertEqual(self._cal(self._points(sign=-1))['sign'], -1)

    def test_one_direction_only_is_rejected(self):
        self.assertIsNone(self._cal(self._points(dirs=(1,))))

    def test_noisy_fit_is_rejected(self):
        self.assertIsNone(self._cal(self._points(noise=0.03)))


if __name__ == '__main__':
    unittest.main()
