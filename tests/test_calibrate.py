"""End-to-end tests of calibrate.py against simcam.py (offline, virtual clock unless noted)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import calibrate as c  # noqa: E402
import simcam as s  # noqa: E402
import proxy as p  # noqa: E402
from tests.support.transport import OfflineServer

_CACHE = {}


def run_sim(key=None, cfg=None, steps=(0.01, 0.02, 0.05, 0.1, 0.2), repeats=2, password=None, **opt_kw):
    """Run a full calibration against a fresh simulator, reusing cached results when requested.

    Args:
        key: Optional hashable cache key; false values disable caching.
        cfg: SimConfig simulator configuration, or None to use defaults.
        steps: Sequence of float relative command magnitudes in generic units.
        repeats: Integer measurement repetitions per step.
        password: Optional string password override; false values use the configured password.
        **opt_kw: Additional keyword arguments for calibration Options.

    Returns:
        R namespace containing sim, cal, client, frag, axes, cont, err, clock,
        and cfg; err holds a calibration exception or None, and dry runs have
        None for frag, axes, and cont.

    Side effects: Runs an offline simulator and calibration, advances its virtual
        clock, stops the server, and populates the shared cache for a truthy key.
    """
    if key and key in _CACHE:
        return _CACHE[key]
    cfg = cfg or s.SimConfig()
    clock = c.VirtualClock()
    sim = s.SimCamera(cfg, clock)
    srv = OfflineServer(sim).start()
    try:
        client = c.OnvifClient(srv.onvif_url, cfg.user, password or cfg.password, 'profile_1', clock, opt_kw.get('max_step', 0.3), 2.5)
        opts = c.Options(steps=steps, repeats=repeats, **opt_kw)
        cal = c.Calibrator(client, c.CallableSource(sim.render, stamp=lambda: sim.capture_time), opts, clock)
        err = None
        try:
            cal.run()
        except Exception as exc:  # noqa: BLE001 - tests inspect it
            err = exc
        frag, axes, cont = cal.result() if not opts.dry_run else (None, None, None)
    finally:
        srv.stop()
    out = type('R', (), dict(sim=sim, cal=cal, client=client, frag=frag, axes=axes, cont=cont, err=err, clock=clock, cfg=cfg))()
    if key:
        _CACHE[key] = out
    return out


def table_errors(sim, axis, table, mag=1.0):
    """Return the maximum absolute measured-versus-true FOV error at nonzero table points.

    Args:
        sim: SimCamera providing the true FOV mapping.
        axis: String axis name, either pan or tilt.
        table: Iterable of (float measured FOV, float generic command) pairs.
        mag: Float zoom magnification used to compute true FOV.

    Returns:
        float maximum absolute FOV error, excluding zero commands.

    Raises:
        ValueError: If the table has no nonzero commands.
    """
    return max(abs(x - sim.true_fov(axis, y, mag)) for x, y in table if y)


class MeasurementTests(unittest.TestCase):
    """Verify image-shift measurements and monotonic fitting."""
    def test_orb_shift_and_phase_crosscheck(self):
        """Verify ORB and phase shifts agree on displacement and pan/tilt FOV signs."""
        scene = s.make_scene(7)
        a = scene[1000:1360, 1500:2140]
        b = scene[1000:1360, 1530:2170]       # view moved right by 30 px: content moves left
        sh = c.estimate_shift(a, b)
        self.assertAlmostEqual(sh.dx, -30.0, delta=0.5)
        self.assertAlmostEqual(sh.dy, 0.0, delta=0.5)
        self.assertAlmostEqual(sh.fov()[0], 2 * 30 / 640.0, delta=0.002)     # +pan FOV
        dx, dy = c.phase_shift(a, b)
        self.assertAlmostEqual(dx, -30.0, delta=1.0)                       # cross-check agrees in sign and size
        up = scene[970:1330, 1500:2140]       # view moved up 30 px: content moves down
        self.assertAlmostEqual(c.estimate_shift(a, up).fov()[1], 2 * 30 / 360.0, delta=0.003)  # +tilt FOV

    def test_isotonic(self):
        """Verify isotonic fitting pools a decreasing pair into equal values."""
        self.assertEqual(c.isotonic([1, 3, 2, 4]), [1, 2.5, 2.5, 4])


class FullRunTests(unittest.TestCase):
    """Verify full calibration results using the shared simulator result r."""

    @classmethod
    def setUpClass(cls):
        """Prepare a shared calibration with inverted asymmetric tilt and unknown move status.

        Returns:
            None.

        Side effects: Stores the cached simulator calibration result in cls.r.
        """
        cfg = s.SimConfig(tilt_inverted=True, tilt_asym=(1.0, 1.3), min_step=0.012, move_status='unknown')
        cls.r = run_sim('main', cfg)

    def test_completes_and_never_uses_forbidden_ops(self):
        """Verify calibration succeeds using only allowed operations and valid authentication."""
        self.assertIsNone(self.r.err)
        self.assertEqual(self.r.sim.forbidden, [])
        allowed = c.OnvifClient.ALLOWED
        self.assertTrue(set(o for _, o in self.r.sim.ops) <= allowed)
        self.assertEqual(self.r.sim.auth_failures, 0)

    def test_sign_detection(self):
        """Verify calibration detects inverted tilt and normal pan directions."""
        self.assertFalse(self.r.axes['pan']['inverted'])
        self.assertTrue(self.r.axes['tilt']['inverted'])

    def test_minimum_step_from_fault(self):
        """Verify rejected small steps establish the minimum generic command."""
        for a in ('pan', 'tilt'):
            self.assertEqual(self.r.frag['calibration'][a]['minimum_generic_step'], 0.02)
            self.assertTrue(any(f == 'InvalidArgVal' and st == 0.01 for _, st, f in self.r.axes[a]['rejected']))

    def test_gain_tables_match_truth(self):
        """Verify sorted gain tables match simulator truth and detect tilt asymmetry."""
        for a in ('pan', 'tilt'):
            t = self.r.frag['calibration'][a]['table']
            self.assertIn([0.0, 0.0], t)
            self.assertEqual([x for x, _ in t], sorted(x for x, _ in t))
            self.assertLess(table_errors(self.r.sim, a, [[x, -y if self.r.frag['calibration'][a]['invert'] else y] for x, y in t]), 0.02, a)
        # inverted tilt: positive FOV needs a negative generic command
        tilt = dict((x, y) for x, y in self.r.frag['calibration']['tilt']['table'])
        self.assertTrue(all((x > 0) == (y > 0) for x, y in tilt.items() if x))
        self.assertTrue(self.r.axes['tilt']['asymmetric'])
        self.assertFalse(self.r.axes['pan']['asymmetric'])

    def test_repeatable_axes_not_flagged(self):
        """Verify repeatable pan measurements do not require closed-loop control."""
        self.assertFalse(self.r.axes['pan']['closed_loop_only'])

    def test_safety_spacing_and_cap(self):
        """Verify calibration movement commands respect the minimum spacing."""
        cmds = [(t, o) for t, o in self.r.sim.commands if o != 'Stop']
        gaps = [b[0] - a[0] for a, b in zip(cmds, cmds[1:])]
        self.assertGreaterEqual(min(gaps), 2.5 - 1e-6)
        self.assertGreater(len(cmds), 20)

    def test_returns_to_start(self):
        """Verify calibration restores the starting position within one percent."""
        ri = self.r.cal.return_info
        self.assertLess(ri['residual_frac'], 0.01)
        pan, tilt, _ = self.r.sim.state()
        self.assertLess(abs(pan), 0.01)
        self.assertLess(abs(tilt), 0.01)

    def test_settle_time_and_move_status(self):
        """Verify settling estimates bound measurements and enable move-status emulation."""
        ms = self.r.frag['move_status']
        settles = [r.settle for r in self.r.cal.recs if r.settle]
        self.assertTrue(0.7 < sorted(settles)[len(settles) // 2] < 2.0)
        self.assertGreaterEqual(ms['base_seconds'] + ms['pan_seconds_per_generic_unit'] * 0.2, max(settles) - 0.05)
        self.assertTrue(ms['emulate'])
        self.assertEqual(self.r.frag['relative_mode'], 'native')

    def test_position_units_reported(self):
        """Verify the position report detects changes in pan coordinates."""
        pos = self.r.cal.position_report()
        self.assertTrue(pos['pan']['changes'])

    def test_fragment_is_accepted_by_proxy(self):
        """Verify calibration output validates, translates correctly, and produces serializable reports."""
        cfg = {**self.r.frag, 'read_only': False}
        p.validate_config(cfg)
        generic = p.translate(0.5, cfg['calibration']['pan'])
        self.assertAlmostEqual(generic, 0.188, delta=0.012)       # sim truth: fov 0.5 -> about 0.188 generic
        report = c.build_report(self.r.cal, self.r.frag, self.r.axes, self.r.cont, {})
        md = c.markdown_report(report)
        self.assertIn('## tilt', md)
        json.dumps(report)


class NoisyAxisTests(unittest.TestCase):
    """Verify deadbands and closed-loop flags for noisy axes."""
    def test_noisy_tilt_gets_bigger_deadband_and_closed_loop_flag(self):
        """Verify noisy tilt receives a larger deadband and a closed-loop-only flag."""
        cfg = s.SimConfig(tilt_noise=(0.05, 0.006), pan_noise=(0.01, 0.0))
        r = run_sim(None, cfg, steps=(0.02, 0.05, 0.2), repeats=2)
        self.assertIsNone(r.err)
        self.assertTrue(r.axes['tilt']['closed_loop_only'])
        self.assertFalse(r.axes['pan']['closed_loop_only'])
        tc = r.frag['calibration']['tilt']
        pc = r.frag['calibration']['pan']
        self.assertGreater(tc['deadband_fov'], 0.6 * min(abs(x) for x, y in tc['table'] if x) + 1e-6)
        self.assertGreater(tc['deadband_fov'], pc['deadband_fov'])


class ZoomTests(unittest.TestCase):
    """Verify per-zoom calibration tables and restoration of the starting view."""
    def test_per_zoom_tables(self):
        """Verify zoom-specific tables match truth and restore zoom and position."""
        cfg = s.SimConfig(zoom=True, zoom_max=3.0, pan_noise=(0.01, 0.0), tilt_noise=(0.01, 0.0))
        r = run_sim(None, cfg, steps=(0.02, 0.05, 0.1, 0.2), repeats=2, zoom_levels=(0.0, 1.0))
        self.assertIsNone(r.err)
        levels = {e['zoom']: e for e in r.frag['calibration']['zoom_levels']}
        self.assertEqual(sorted(levels), [0.0, 1.0])
        for z, mag in ((0.0, 1.0), (1.0, 3.0)):
            for a in ('pan', 'tilt'):
                t = levels[z][a]['table']
                self.assertLess(table_errors(r.sim, a, t, mag), 0.03 * max(1.0, mag), (z, a))
        # same generic command moves 3x further at 3x zoom, so the same FOV needs about a third of the command
        g1 = p.translate(0.3, levels[0.0]['pan'])
        g3 = p.translate(0.3, levels[1.0]['pan'])
        self.assertAlmostEqual(g3, g1 / 3.0, delta=0.02)
        self.assertAlmostEqual(r.sim.state()[2], 0.0, delta=0.02)      # zoom restored
        self.assertLess(r.cal.return_info['residual_frac'], 0.01)


class ContinuousTests(unittest.TestCase):
    """Verify continuous-motion calibration and native-motion fallback."""
    def test_no_relative_move_camera(self):
        """Verify continuous calibration measures rates and latency without relative moves."""
        cfg = s.SimConfig(relative_move=False, tilt_inverted=True, cont_rate=(0.8, 0.5), cont_latency=0.25)
        r = run_sim(None, cfg, steps=(0.05,), repeats=2, cont_durations=(0.5, 1.0, 1.5))
        self.assertIsNone(r.err)
        self.assertEqual(r.frag['relative_mode'], 'continuous')
        cb = r.frag['continuous']
        self.assertAlmostEqual(cb['pan']['fov_per_second'], 2 * 0.8 * 0.2, delta=0.02)
        self.assertAlmostEqual(cb['tilt']['fov_per_second'], 2 * 0.5 * 0.2, delta=0.02)
        self.assertAlmostEqual(cb['pan']['offset_s'], 0.25, delta=0.1)
        self.assertEqual(cb['pan']['velocity'], 0.2)
        self.assertEqual(cb['tilt']['velocity'], 0.2)       # inverted axis needs the opposite velocity
        self.assertGreater(cb['min_pulse_s'], cb['pan']['offset_s'])
        self.assertNotIn('RelativeMove', [o for _, o in r.sim.ops])
        self.assertLess(r.cal.return_info['residual_frac'], 0.01)

    def test_relative_move_runtime_fallback(self):
        # Node info claims nothing useful but RelativeMove faults ActionNotSupported: auto mode falls back.
        """Verify an unsupported relative move triggers automatic continuous-mode fallback."""
        cfg = s.SimConfig(relative_move=False)
        clock = c.VirtualClock()
        sim = s.SimCamera(cfg, clock)
        sim.op_GetNodes = lambda el, now: s.SimCamera.op_GetNodes(sim, el, now).replace('</tt:SupportedPTZSpaces>', '<tt:RelativePanTiltTranslationSpace><tt:URI>%s</tt:URI></tt:RelativePanTiltTranslationSpace></tt:SupportedPTZSpaces>' % p.GENERIC)
        srv = OfflineServer(sim).start()
        try:
            client = c.OnvifClient(srv.onvif_url, cfg.user, cfg.password, 'profile_1', clock, 0.3, 2.5)
            cal = c.Calibrator(client, c.CallableSource(sim.render), c.Options(steps=(0.05,), repeats=2), clock)
            cal.run()
        finally:
            srv.stop()
        frag = cal.result()[0]
        self.assertEqual(frag['relative_mode'], 'continuous')
        self.assertIn('continuous', frag)

    def test_native_camera_with_continuous_flag(self):
        """Verify optional continuous measurements preserve native mode and gain tables."""
        r = run_sim(None, s.SimConfig(), steps=(0.05, 0.2), repeats=2, measure_continuous=True)
        self.assertEqual(r.frag['relative_mode'], 'native')
        self.assertIn('continuous', r.frag)
        self.assertIn('table', r.frag['calibration']['pan'])


class SafetyTests(unittest.TestCase):
    """Verify calibration safety limits, aborts, and return-to-start behavior."""
    def test_bad_password_aborts_after_one_request(self):
        """Verify authentication failure aborts after one request and blocks retries."""
        r = run_sim(None, s.SimConfig(), password='wrong')
        self.assertIsInstance(r.err, c.AuthAbort)
        self.assertEqual(r.sim.requests_total, 1)
        self.assertEqual([o for _, o in r.sim.ops], ['GetStatus'])
        self.assertEqual(r.sim.commands, [])
        with self.assertRaises(c.AuthAbort):
            r.client.get_status()            # never retried: nothing leaves the process
        self.assertEqual(r.sim.requests_total, 1)

    def test_hard_cap_and_whitelist(self):
        """Verify unsafe movements and forbidden operations are rejected before requests."""
        cfg = s.SimConfig()
        sim = s.SimCamera(cfg, c.VirtualClock())
        srv = OfflineServer(sim).start()
        try:
            cl = c.OnvifClient(srv.onvif_url, cfg.user, cfg.password, 'profile_1', sim.clock, 0.3, 2.5)
            with self.assertRaises(c.SafetyError):
                cl.relative_move(0.31, 0)
            with self.assertRaises(c.SafetyError):
                cl.relative_move(0, -0.5)
            with self.assertRaises(c.SafetyError):
                cl.continuous_move(0.5, 0, 2)
            with self.assertRaises(c.SafetyError):
                cl._call('SetPreset')
            self.assertEqual(sim.requests_total, 0)
        finally:
            srv.stop()

    def test_steps_above_cap_rejected_by_cli(self):
        """Verify the CLI rejects calibration steps exceeding the movement cap."""
        args = c.parse_args(['--onvif-url', 'http://127.0.0.1:1/x', '--user', 'u', '--steps', '0.2,0.5', '--max-step', '0.3'])
        os.environ['CAMERA_PASSWORD'] = 'x'
        with self.assertRaises(SystemExit):
            c.run(args, clock=c.VirtualClock(), source=c.CallableSource(lambda: None))

    def test_dry_run_only_reads(self):
        """Verify dry-run calibration performs only read operations and no movements."""
        r = run_sim(None, s.SimConfig(), dry_run=True)
        self.assertIsNone(r.err)
        self.assertEqual(r.sim.commands, [])
        self.assertTrue(set(o for _, o in r.sim.ops) <= {'GetStatus', 'GetPresets', 'GetNodes'})

    def test_returns_in_finally_after_failure_mid_run(self):
        """Verify a frame-source failure still restores the starting position."""
        cfg = s.SimConfig()
        clock = c.VirtualClock()
        sim = s.SimCamera(cfg, clock)
        n = {'i': 0}

        def flaky():
            """Render simulator frames until the frame source fails on its 120th call.

            Returns:
                numpy.ndarray rendered simulator frame on calls other than the 120th.

            Raises:
                CalibrationError: On the 120th call to simulate a frame source failure.

            Side effects: Increments the shared frame call counter.
            """
            n['i'] += 1
            if n['i'] == 120:
                raise c.CalibrationError('frame source died')
            return sim.render()

        srv = OfflineServer(sim).start()
        try:
            client = c.OnvifClient(srv.onvif_url, cfg.user, cfg.password, 'profile_1', clock, 0.3, 2.5)
            cal = c.Calibrator(client, c.CallableSource(flaky), c.Options(steps=(0.05, 0.2), repeats=2), clock)
            with self.assertRaises(c.CalibrationError):
                cal.run()
        finally:
            srv.stop()
        self.assertGreater(len(sim.commands), 4)                    # it had started moving
        self.assertIn('AbsoluteMove', [o for _, o in sim.commands])  # and still went home
        pan, tilt, _ = sim.state()
        self.assertLess(abs(pan), 0.01)
        self.assertLess(abs(tilt), 0.01)

    def test_return_preset(self):
        """Verify returning by preset avoids absolute moves and restores the starting view."""
        r = run_sim(None, s.SimConfig(), steps=(0.05, 0.2), repeats=2, return_preset='1')
        self.assertIn('GotoPreset', [o for _, o in r.sim.commands])
        self.assertNotIn('AbsoluteMove', [o for _, o in r.sim.commands])
        self.assertLess(r.cal.return_info['residual_frac'], 0.01)


class CliSmokeTest(unittest.TestCase):
    """Verify CLI calibration outputs and ONVIF snapshot acquisition."""
    def test_cli_with_http_snapshot_virtual_clock(self):
        """Verify CLI snapshot calibration writes valid fragments and reports with a virtual clock."""
        cfg = s.SimConfig(settle_base=0.25, settle_per_unit=0.5, onset_delay=0.05, cont_latency=0.1)
        sim = s.SimCamera(cfg, c.VirtualClock())
        srv = OfflineServer(sim).start()
        os.environ['CAMERA_PASSWORD'] = cfg.password
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, 'frag.json')
            args = c.parse_args(['--onvif-url', srv.onvif_url, '--user', cfg.user, '--snapshot-url', srv.snapshot_url, '--steps', '0.05,0.2',
                                 '--repeats', '2', '--min-interval', '0.05', '--poll-interval', '0.05', '--quiet-s', '0.25', '--max-settle', '3',
                                 '--max-step', '0.3', '--out', out])
            try:
                code, report = c.run(args, clock=sim.clock, log=lambda *a: None)
            finally:
                srv.stop()
            self.assertEqual(code, 0)
            frag = json.loads(Path(out).read_text())
            self.assertEqual(set(frag), {'version', 'read_only', 'strip_speed', 'calibration', 'move_status', 'relative_mode'})
            self.assertTrue(Path(d, 'frag_report.json').exists() and Path(d, 'frag_report.md').exists())
            self.assertLess(report['return']['residual_frac'], 0.01)
            self.assertAlmostEqual(p.translate(0.5, frag['calibration']['pan']), 0.188, delta=0.03)

    def test_onvif_snapshot_uri_source(self):
        """Verify ONVIF snapshot discovery yields the expected image and profile."""
        cfg = s.SimConfig()
        sim = s.SimCamera(cfg, c.VirtualClock())
        srv = OfflineServer(sim).start()
        try:
            client = c.OnvifClient(srv.onvif_url, cfg.user, cfg.password)
            img = c.OnvifSnapshotSource(client, cfg.user, cfg.password).grab()
            self.assertEqual(img.shape[:2], (360, 640))
            self.assertEqual(c.OnvifClient(srv.onvif_url, cfg.user, cfg.password).get_profiles(), ['profile_1'])
        finally:
            srv.stop()


if __name__ == '__main__':
    unittest.main()
