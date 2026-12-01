"""Calibration quality rules (STEP 4): deadband, plateaus, stale frames, symmetrisation."""
import unittest

import calibrate as c
import simcam as s
from tests.test_calibrate import run_sim


def recs(axis, data, phase='main'):
    """Convert grouped FOV measurements into calibration records.

    Args:
        axis: Axis name (str), such as pan or tilt.
        data: Mapping from (direction, step) tuples to lists of float FOV measurements.
        phase: Calibration phase name (str), defaulting to main.

    Returns:
        list[Rec]: Records with repeat indices assigned within each measurement group."""
    out = []
    for (d, step), values in data.items():
        for i, v in enumerate(values):
            out.append(c.Rec(phase, axis, d, step, i, fov=v))
    return out


def tapo_c500_tilt():
    """Build records from the Tapo C500 tilt field measurements.

    Field data from examples/tapo-c500-NOTES.md has inverted tilt: positive
    generic motion moves down. Steps <= 0.05 moved about 0.016 FOV and were
    not repeatable, sometimes producing no motion; steps >= 0.1 are tight.

    Returns:
        list[Rec]: Main-phase tilt records spanning unreliable and reliable steps."""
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
    """Verify unreliable motion is excluded from calibrated deadbands."""
    def test_c500_tilt_excludes_unreliable_region(self):
        """Exclude unreliable C500 tilt steps while preserving inversion and a sorted table."""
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
        """Reject an axis with no reliably repeatable step."""
        data = {(d, st): [d * 0.02, d * 0.005] for st in (0.02, 0.05) for d in (1, -1)}
        b = c.build_axis('tilt', recs('tilt', data))
        self.assertFalse(b['ok'])
        self.assertTrue(any('reliably' in n for n in b['notes']))

    def test_one_direction_only_is_not_reliable(self):
        """Reject calibration measurements that cover only one direction."""
        data = {(1, 0.1): [0.08, 0.081], (1, 0.2): [0.2, 0.2]}
        self.assertFalse(c.build_axis('pan', recs('pan', data))['ok'])

    def test_single_repeat_is_not_reliable(self):
        """Reject steps measured only once per direction."""
        data = {(1, 0.1): [0.08], (-1, 0.1): [-0.08]}
        self.assertFalse(c.build_axis('pan', recs('pan', data))['ok'])

    def test_wrong_sign_repeat_is_not_reliable(self):
        """Reject repeated movements with inconsistent displacement signs."""
        data = {(1, 0.1): [0.08, -0.08], (-1, 0.1): [-0.08, -0.081]}
        self.assertFalse(c.build_axis('pan', recs('pan', data))['ok'])


class PlateauTests(unittest.TestCase):
    """Verify plateau collapse preserves distinct calibration points."""
    def test_collapse_keeps_smallest_step_of_a_plateau(self):
        """Retain the smallest command step in each displacement plateau."""
        out = c.collapse_plateau({0.015: 0.0162, 0.02: 0.0163, 0.05: 0.0165, 0.1: 0.0853})
        self.assertEqual(sorted(out), [0.015, 0.1])

    def test_plateau_gives_no_unequal_duplicate_points(self):
        """Collapse plateaus without duplicate or clustered low-displacement table points."""
        data = {}
        for st, m in ((0.015, 0.0162), (0.02, 0.0165), (0.05, 0.0165), (0.1, 0.0853), (0.2, 0.2871)):
            data[(1, st)] = [m, m * 1.01]
            data[(-1, st)] = [-m, -m * 1.01]
        b = c.build_axis('pan', recs('pan', data))
        pos = [x for x, _ in b['config']['table'] if x > 0]
        self.assertEqual(len(pos), len({round(x, 3) for x in pos}))
        self.assertLess(sum(1 for x in pos if x < 0.03), 2)


class SymmetrisationTests(unittest.TestCase):
    """Verify symmetric calibration requires evidence in both directions."""
    def test_symmetric_points_need_support_on_both_sides(self):
        """Emit symmetric table points only for steps supported in both directions."""
        data = {(1, 0.1): [0.08, 0.081], (-1, 0.1): [-0.08, -0.081], (1, 0.2): [0.2, 0.2]}
        b = c.build_axis('pan', recs('pan', data))
        self.assertTrue(b['ok'])
        self.assertTrue(all(abs(y) <= 0.1 for _, y in b['config']['table']))


class FrameTimingTests(unittest.TestCase):
    """Verify frame freshness and motion-onset classification."""
    def test_delayed_frames_with_capture_stamps_still_measure_correctly(self):
        """Accept timestamped delayed frames and report nonnegative motion onset."""
        r = run_sim(None, s.SimConfig(frame_delay=0.7), steps=(0.05, 0.2), repeats=2)
        self.assertIsNone(r.err)
        ok = [x for x in r.cal.recs if x.status == 'ok']
        self.assertTrue(ok)
        for x in ok:
            self.assertGreaterEqual(x.onset, 0.0)

    def test_frames_that_never_refresh_are_reported_as_no_fresh_frame(self):
        """Classify permanently stale frames as a no-fresh-frame timeout."""
        clock = c.VirtualClock()
        old = s.SimCamera(s.SimConfig(), clock).render()
        cal = c.Calibrator(None, c.CallableSource(lambda: old, stamp=lambda: clock.now() - 100.0),
                           c.Options(), clock)
        res = cal.wait_settle(clock.now(), c.small_gray(old), sample_status=False)
        self.assertEqual(res.state, 'no_fresh_frame')
        self.assertTrue(res.timed_out)

    def test_still_camera_is_no_onset_not_unsettled(self):
        """Classify a still camera as no onset without a settling timeout."""
        clock = c.VirtualClock()
        img = s.SimCamera(s.SimConfig(), clock).render()
        cal = c.Calibrator(None, c.CallableSource(lambda: img, stamp=lambda: clock.now()), c.Options(), clock)
        res = cal.wait_settle(clock.now(), c.small_gray(img), sample_status=False)
        self.assertEqual(res.state, 'no_onset')
        self.assertFalse(res.timed_out)


class ContinuousFitTests(unittest.TestCase):
    """Verify continuous fits require reliable bidirectional measurements."""
    def _cal(self, pts):
        """Fit continuous pan motion to the supplied measurements.

        Args:
            pts: List of (duration seconds, displacement FOV, direction) tuples.

        Returns:
            dict or None: Accepted pan fit, or None when the measurements are rejected."""
        cal = c.Calibrator(None, None, c.Options(), c.VirtualClock())
        cal.cont_points['pan'] = pts
        return cal.fit_continuous().get('pan')

    @staticmethod
    def _points(rate=0.05, offset=0.3, noise=0.0, sign=1, dirs=(1, -1)):
        """Generate repeated continuous-motion measurements for each direction.

        Args:
            rate: Motion rate (float) in FOV per second.
            offset: Latency (float) in seconds subtracted from each duration.
            noise: Alternating displacement jitter (float) in FOV.
            sign: Displacement polarity (int), normally 1 or -1.
            dirs: Iterable of direction signs (int) to label the measurements.

        Returns:
            list[tuple]: Duration seconds, signed displacement FOV, and direction triples."""
        pts = []
        for d in dirs:
            for T in (0.5, 1.0, 1.5):
                for rep in range(2):
                    jitter = noise * (1 if rep else -1)
                    pts.append((T, sign * (rate * (T - offset) + jitter), d))
        return pts

    def test_clean_fit_is_accepted_per_direction(self):
        """Accept clean bidirectional fits with the expected rate and latency."""
        fit = self._cal(self._points())
        self.assertAlmostEqual(fit['rate'], 0.05, delta=0.002)
        self.assertAlmostEqual(fit['latency'], 0.3, delta=0.03)
        self.assertEqual(len(fit['direction_fits']), 2)

    def test_inverted_axis_gets_negative_sign(self):
        """Assign a negative sign to an inverted continuous-motion axis."""
        self.assertEqual(self._cal(self._points(sign=-1))['sign'], -1)

    def test_one_direction_only_is_rejected(self):
        """Reject continuous-motion fits with measurements in only one direction."""
        self.assertIsNone(self._cal(self._points(dirs=(1,))))

    def test_noisy_fit_is_rejected(self):
        """Reject continuous-motion measurements with excessive noise."""
        self.assertIsNone(self._cal(self._points(noise=0.03)))


if __name__ == '__main__':
    unittest.main()
