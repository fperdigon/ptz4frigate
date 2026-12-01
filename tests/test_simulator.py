"""The physical simulator's own behaviour (STEP 6): timeouts, stop dynamics, dead reckoning, C500 profile."""
import unittest
import xml.etree.ElementTree as ET

import proxy as p
import simcam as s
from clocks import VirtualClock
from tests.test_calibrate import run_sim


def ask(sim, op, inner=''):
    """Send a signed PTZ request for profile_1 to the simulator and parse the reply.

    Args:
        sim: SimCamera to call.
        op: PTZ operation name.
        inner: extra XML placed after the ProfileToken element.

    Returns:
        Parsed response root element.

    Side effects: advances the simulator's state; asserts the HTTP status is 200.
    """
    root = p.soap(ET.fromstring(f'<x:{op} xmlns:x="{p.PTZ}" xmlns:tt="{p.TT}"><x:ProfileToken>profile_1</x:ProfileToken>{inner}</x:{op}>'))
    p.sign(root, sim.cfg.user, sim.cfg.password)
    code, data = sim.handle(p.serialize(root))
    assert code == 200, data
    return p.parse(data)


def cont(sim, x, y, timeout=None):
    """Issue a ContinuousMove with the given velocity.

    Args:
        sim: SimCamera to call.
        x: pan velocity.
        y: tilt velocity.
        timeout: optional move timeout in seconds; omitted from the request when None.

    Returns:
        Parsed response root element.
    """
    t = '' if timeout is None else f'<x:Timeout>PT{timeout}S</x:Timeout>'
    return ask(sim, 'ContinuousMove', f'<x:Velocity><tt:PanTilt x="{x}" y="{y}"/></x:Velocity>{t}')


def position(sim):
    """Read the position the camera reports through GetStatus.

    Args:
        sim: SimCamera to query.

    Returns:
        (pan, tilt) floats from the reported PanTilt position.
    """
    r = ask(sim, 'GetStatus')
    pt = r.find('.//' + p.q(p.TT, 'Position') + '/' + p.q(p.TT, 'PanTilt'))
    return float(pt.get('x')), float(pt.get('y'))


class SimulatorDynamicsTests(unittest.TestCase):
    """Tests of the simulator's motion timing, stop coasting and position reporting.

    """
    def make(self, **kw):
        """Build a noiseless, zero-latency simulator on a virtual clock.

        Args:
            **kw: extra SimConfig fields (these may override the defaults above).

        Returns:
            (SimCamera, VirtualClock) tuple.
        """
        clock = VirtualClock()
        return s.SimCamera(s.SimConfig(pan_noise=(0, 0), tilt_noise=(0, 0), cont_latency=0.0, **kw), clock), clock

    def test_continuous_move_stops_by_itself_at_its_timeout(self):
        """A continuous move with a timeout stops by itself when it expires."""
        sim, clock = self.make()
        cont(sim, 0.5, 0, timeout=1)
        clock.sleep(1.0)
        at_timeout = sim.state()[0]
        clock.sleep(5.0)
        self.assertAlmostEqual(sim.state()[0], at_timeout, places=9)
        self.assertGreater(at_timeout, 0.1)

    def test_move_without_timeout_keeps_going_until_stop(self):
        """Without a timeout a continuous move runs until an explicit Stop freezes it."""
        sim, clock = self.make()
        cont(sim, 0.5, 0)
        clock.sleep(2.0)
        a = sim.state()[0]
        clock.sleep(2.0)
        self.assertGreater(sim.state()[0], a)
        ask(sim, 'Stop')
        frozen = sim.state()[0]
        clock.sleep(2.0)
        self.assertEqual(sim.state()[0], frozen)

    def test_stop_dynamics_coast_after_stop(self):
        """After Stop the camera coasts for cont_stop_coast seconds before halting."""
        sim, clock = self.make(cont_stop_coast=0.5)
        cont(sim, 0.5, 0)
        clock.sleep(1.0)
        ask(sim, 'Stop')
        at_stop = sim.state()[0]
        clock.sleep(2.0)
        self.assertAlmostEqual(sim.state()[0] - at_stop, 0.8 * 0.5 * 0.5, places=6)   # rate 0.4/s for 0.5 s

    def test_start_latency_is_separate_from_stop_coast(self):
        """Start latency delays motion onset independently of stop coasting."""
        clock = VirtualClock()
        sim = s.SimCamera(s.SimConfig(cont_latency=0.4, cont_stop_coast=0.0), clock)
        cont(sim, 0.5, 0)
        clock.sleep(0.4)
        self.assertEqual(sim.state()[0], 0.0)

    def test_dead_reckoned_position_follows_commands_not_motion(self):
        """In dead-reckoned mode the reported position follows commands, not physical motion."""
        sim, clock = self.make(position_mode='dead_reckoned', tilt_position_dead=False)
        ask(sim, 'RelativeMove', f'<x:Translation><tt:PanTilt x="0.1" y="0" space="{p.GENERIC}"/></x:Translation>')
        self.assertAlmostEqual(position(sim)[0], 0.05)                # instantly, before anything moved
        self.assertEqual(sim.state()[0], 0.0)
        cont(sim, 0.4, 0, timeout=2)
        clock.sleep(1.0)
        self.assertAlmostEqual(position(sim)[0], 0.05 + 0.4 * 0.5 * 1.0)
        clock.sleep(5.0)
        self.assertAlmostEqual(position(sim)[0], 0.05 + 0.4 * 0.5 * 2.0)   # ends at the timeout
        clock.sleep(5.0)
        self.assertAlmostEqual(position(sim)[0], 0.05 + 0.4 * 0.5 * 2.0)

    def test_true_position_follows_physics(self):
        """The true simulated position follows the physics model after a relative move."""
        sim, clock = self.make()
        ask(sim, 'RelativeMove', f'<x:Translation><tt:PanTilt x="0.1" y="0" space="{p.GENERIC}"/></x:Translation>')
        clock.sleep(10)
        self.assertAlmostEqual(position(sim)[0], sim.state()[0] * 0.5, places=5)


class C500RegressionTests(unittest.TestCase):
    """Calibration run against the Tapo C500 profile, shared by all tests in the class.

    """
    @classmethod
    def setUpClass(cls):
        """Run the calibration once against the C500 profile and keep the result as cls.r.

        Side effects: runs a simulated calibration.
        """
        cls.r = run_sim(None, s.c500_profile(), steps=(0.015, 0.02, 0.05, 0.1, 0.2, 0.3), repeats=2)

    def test_run_completes_and_pan_is_emitted(self):
        """The calibration run finishes without error and emits a fragment with a working pan axis."""
        self.assertIsNone(self.r.err)
        self.assertIsNotNone(self.r.frag)
        self.assertTrue(self.r.axes['pan']['ok'])

    def test_tilt_is_inverted_and_unreliable_small_steps_are_excluded(self):
        """Tilt is detected as inverted and unreliable small steps are excluded from its calibration."""
        tilt = self.r.frag['calibration']['tilt']
        self.assertTrue(tilt['invert'])
        self.assertGreaterEqual(tilt['minimum_generic_step'], 0.1)
        self.assertGreater(tilt['deadband_fov'], 0.05)
        self.assertTrue(all(abs(y) >= 0.1 for _, y in tilt['table'] if y))

    def test_tilt_is_asymmetric_and_flagged(self):
        """The calibration flags the C500 tilt axis as asymmetric."""
        self.assertTrue(self.r.axes['tilt']['asymmetric'])


if __name__ == '__main__':
    unittest.main()
