"""The physical simulator's own behaviour (STEP 6): timeouts, stop dynamics, dead reckoning, C500 profile."""
import unittest
import xml.etree.ElementTree as ET

import proxy as p
import simcam as s
from clocks import VirtualClock
from tests.test_calibrate import run_sim


def ask(sim, op, inner=''):
    root = p.soap(ET.fromstring(f'<x:{op} xmlns:x="{p.PTZ}" xmlns:tt="{p.TT}"><x:ProfileToken>profile_1</x:ProfileToken>{inner}</x:{op}>'))
    p.sign(root, sim.cfg.user, sim.cfg.password)
    code, data = sim.handle(p.serialize(root))
    assert code == 200, data
    return p.parse(data)


def cont(sim, x, y, timeout=None):
    t = '' if timeout is None else f'<x:Timeout>PT{timeout}S</x:Timeout>'
    return ask(sim, 'ContinuousMove', f'<x:Velocity><tt:PanTilt x="{x}" y="{y}"/></x:Velocity>{t}')


def position(sim):
    r = ask(sim, 'GetStatus')
    pt = r.find('.//' + p.q(p.TT, 'Position') + '/' + p.q(p.TT, 'PanTilt'))
    return float(pt.get('x')), float(pt.get('y'))


class SimulatorDynamicsTests(unittest.TestCase):
    def make(self, **kw):
        clock = VirtualClock()
        return s.SimCamera(s.SimConfig(pan_noise=(0, 0), tilt_noise=(0, 0), cont_latency=0.0, **kw), clock), clock

    def test_continuous_move_stops_by_itself_at_its_timeout(self):
        sim, clock = self.make()
        cont(sim, 0.5, 0, timeout=1)
        clock.sleep(1.0)
        at_timeout = sim.state()[0]
        clock.sleep(5.0)
        self.assertAlmostEqual(sim.state()[0], at_timeout, places=9)
        self.assertGreater(at_timeout, 0.1)

    def test_move_without_timeout_keeps_going_until_stop(self):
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
        sim, clock = self.make(cont_stop_coast=0.5)
        cont(sim, 0.5, 0)
        clock.sleep(1.0)
        ask(sim, 'Stop')
        at_stop = sim.state()[0]
        clock.sleep(2.0)
        self.assertAlmostEqual(sim.state()[0] - at_stop, 0.8 * 0.5 * 0.5, places=6)   # rate 0.4/s for 0.5 s

    def test_start_latency_is_separate_from_stop_coast(self):
        clock = VirtualClock()
        sim = s.SimCamera(s.SimConfig(cont_latency=0.4, cont_stop_coast=0.0), clock)
        cont(sim, 0.5, 0)
        clock.sleep(0.4)
        self.assertEqual(sim.state()[0], 0.0)

    def test_dead_reckoned_position_follows_commands_not_motion(self):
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
        sim, clock = self.make()
        ask(sim, 'RelativeMove', f'<x:Translation><tt:PanTilt x="0.1" y="0" space="{p.GENERIC}"/></x:Translation>')
        clock.sleep(10)
        self.assertAlmostEqual(position(sim)[0], sim.state()[0] * 0.5, places=5)


class C500RegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = run_sim(None, s.c500_profile(), steps=(0.015, 0.02, 0.05, 0.1, 0.2, 0.3), repeats=2)

    def test_run_completes_and_pan_is_emitted(self):
        self.assertIsNone(self.r.err)
        self.assertIsNotNone(self.r.frag)
        self.assertTrue(self.r.axes['pan']['ok'])

    def test_tilt_is_inverted_and_unreliable_small_steps_are_excluded(self):
        tilt = self.r.frag['calibration']['tilt']
        self.assertTrue(tilt['invert'])
        self.assertGreaterEqual(tilt['minimum_generic_step'], 0.1)
        self.assertGreater(tilt['deadband_fov'], 0.05)
        self.assertTrue(all(abs(y) >= 0.1 for _, y in tilt['table'] if y))

    def test_tilt_is_asymmetric_and_flagged(self):
        self.assertTrue(self.r.axes['tilt']['asymmetric'])


if __name__ == '__main__':
    unittest.main()
