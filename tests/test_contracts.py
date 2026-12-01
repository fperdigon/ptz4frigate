"""Calibration artifacts must execute correctly, not merely look plausible."""
import json
from pathlib import Path
import unittest

import calibrate as c
import proxy as p
import simcam as s
from tests.test_calibrate import run_sim
from tests.test_proxy import request, fov_move
from tests.support.transport import SimulatorTransport


def runtime(fragment, mode=None):
    """Build a writable proxy from an independent copy of a calibration artifact.

    Args:
        fragment: dict containing the calibration configuration to copy.
        mode: str relative movement mode override, or None to retain the artifact mode.

    Returns:
        p.Proxy configured for a simulator endpoint with fixed test credentials.

    Raises:
        ValueError: If the copied configuration is invalid.
    """
    cfg = json.loads(json.dumps(fragment))
    cfg['read_only'] = False
    if mode:
        cfg['relative_mode'] = mode
    return p.Proxy(cfg, 'http://simulator.invalid', '', 'admin', 'secret', 'client', 'client-secret')


class Contracts(unittest.TestCase):
    """Verify calibration artifacts satisfy runtime motion and validation contracts."""
    def test_generated_native_and_continuous_displacement(self):
        """Ensure generated native and continuous calibrations produce requested signed displacements."""
        cfg = s.SimConfig(pan_inverted=True, tilt_inverted=True, cont_latency=0.25,
                          pan_noise=(0, 0), tilt_noise=(0, 0))
        r = run_sim('contract', cfg, steps=(0.05, 0.1, 0.2), repeats=2, measure_continuous=True)
        self.assertIsNone(r.err)
        for mode in ('native', 'continuous'):
            for sign in (-1, 1):
                clock = c.VirtualClock()
                sim = s.SimCamera(cfg, clock)
                proxy = runtime(r.frag, mode)
                proxy.camera_user, proxy.camera_password = cfg.user, cfg.password
                proxy.opener = SimulatorTransport(sim)
                proxy.now = clock.now
                proxy.wait = lambda cancel, seconds: clock.sleep(seconds) or cancel.is_set()
                # Queue workers until handle has released the protocol lock.
                jobs = []
                proxy.spawn = jobs.append
                target = (sign * 0.25, -sign * 0.20)
                code, _, _ = proxy.handle(request('RelativeMove', fov_move(*target)), 'application/soap+xml')
                self.assertEqual(code, 200)
                for job in jobs:
                    job()
                clock.sleep(10)
                pan, tilt, _ = sim.state()
                self.assertAlmostEqual(2 * pan, target[0], delta=0.025, msg=mode + ' pan')
                self.assertAlmostEqual(2 * tilt, target[1], delta=0.025, msg=mode + ' tilt')

    def test_partial_continuous_artifact_is_runtime_valid(self):
        """Ensure any emitted partial continuous calibration is accepted by the runtime."""
        clock = c.VirtualClock()
        cal = c.Calibrator(None, None, c.Options(measure_continuous=True), clock)
        cal.mode = 'continuous'
        cal.cont_points['pan'] = [(t, .02 * (t - .25), d) for d in (-1, 1) for t in (.5, 1, 1.5)]
        fragment, _, _ = cal.result()
        if fragment is not None:
            runtime(fragment)

    def test_zoom_direction_cannot_cross_zero(self):
        """Reject continuous calibration rates that reverse direction across zoom levels."""
        cfg = json.loads(Path('tests/fixtures/config.json').read_text())
        cfg.update(relative_mode='continuous', continuous={'pan_velocity': .2, 'tilt_velocity': .2,
                   'pan_units_per_second': .1, 'tilt_units_per_second': .1})
        cfg['calibration']['zoom_levels'] = [
            {'zoom': 0, 'continuous': {'pan_units_per_second': .1}},
            {'zoom': 1, 'continuous': {'pan_units_per_second': -.1}}]
        with self.assertRaises(ValueError):
            p.validate_config(cfg)

    def test_start_delay_is_added(self):
        """Include startup latency in each axis pulse duration."""
        cfg = json.loads(Path('tests/fixtures/config.json').read_text())
        cfg.update(relative_mode='continuous', continuous={'pan_velocity': .2, 'tilt_velocity': .2,
                   'pan_units_per_second': .1, 'tilt_units_per_second': .2, 'latency_s': .25})
        proxy = runtime(cfg)
        self.assertEqual(proxy.plan_pulse((.1, .1)), [('tilt', .2, .75), ('pan', .2, 1.25)])


if __name__ == '__main__':
    unittest.main()
