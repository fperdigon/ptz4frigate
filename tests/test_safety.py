import math
import unittest
from unittest.mock import Mock

import calibrate as c


class SafetyContracts(unittest.TestCase):
    """Verify validation, cleanup, and motion-failure safety contracts."""
    def test_all_numeric_options_reject_nan_before_io(self):
        """Reject nonfinite or negative numeric options before camera I/O."""
        fields = ('max_step', 'min_interval', 'spread_threshold', 'poll_interval', 'quiet_s',
                  'max_settle', 'onset_timeout', 'return_tolerance', 'drift_limit', 'cont_velocity')
        for field in fields:
            for value in (float('nan'), float('inf'), -1):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    c.Options(**{field: value})
        for field in ('steps', 'cont_durations', 'zoom_levels'):
            with self.assertRaises(ValueError):
                c.Options(**{field: (math.nan,)})

    def test_stop_failure_and_dead_frames_do_not_prevent_home_command(self):
        """Attempt and confirm the home command despite stop and frame failures."""
        client = Mock(blocked=False)
        client.stop.side_effect = c.CalibrationError('Stop failed')
        client.get_status.return_value = c.Status(pan=0, tilt=0, zoom=0)
        source = Mock()
        source.grab.side_effect = c.CalibrationError('no frames')
        cal = c.Calibrator(client, source, c.Options(), c.VirtualClock())
        cal.start_status = c.Status(pan=0, tilt=0, zoom=0)
        cal.return_home()
        client.stop.assert_called_once()
        client.absolute_move.assert_called_once_with(0, 0, 0)
        self.assertFalse(cal.return_info['stop_confirmed'])
        self.assertTrue(cal.return_info['home_confirmed'])

    def test_home_failure_does_not_skip_stop(self):
        """Attempt stopping even when returning to the home preset fails."""
        client = Mock(blocked=False)
        client.goto_preset.side_effect = c.CalibrationError('preset rejected')
        cal = c.Calibrator(client, None, c.Options(return_preset='home'), c.VirtualClock())
        cal.return_home()
        client.stop.assert_called_once()
        client.goto_preset.assert_called_once_with('home')
        self.assertFalse(cal.return_info['home_confirmed'])

    def test_auth_latch_prevents_cleanup_requests(self):
        """Suppress cleanup requests when authentication has blocked the client."""
        client = Mock(blocked=True)
        cal = c.Calibrator(client, None, c.Options(), c.VirtualClock())
        cal.return_home()
        client.stop.assert_not_called()
        client.absolute_move.assert_not_called()
        self.assertFalse(cal.return_info['home_confirmed'])


    def _ladder(self, faults):
        """Build a mocked calibration ladder with step-specific faults.

        Args:
            faults: Mapping from float command steps to fault strings.

        Returns:
            tuple: Calibrator, mock client, and mutable list of recorded movement calls."""
        client = Mock(blocked=False)
        cal = c.Calibrator(client, None, c.Options(steps=(0.02, 0.05, 0.1), repeats=1), c.VirtualClock())
        calls = []
        def do_move(phase, axis, d, step, rep):
            """Record a simulated move and apply any configured step fault.

            Args:
                phase: Calibration phase name (str).
                axis: Axis name (str).
                d: Motion direction sign (int), normally 1 or -1.
                step: Command step magnitude (float).
                rep: Repeat index (int).

            Returns:
                tuple[Rec, None]: Measurement or failure record and no reference frame.

            Side effects: Append the axis, direction, and step to the captured calls list."""
            calls.append((axis, d, step))
            rec = c.Rec(phase, axis, d, step, rep)
            fault = faults.get(step)
            if fault:
                rec.status, rec.fault = 'failed', fault
            else:
                rec.fov = d * step * 3
            return rec, None
        cal.do_move = do_move
        cal.drift_control = lambda ref: None
        return cal, client, calls

    def test_unsettled_measurement_stops_the_ladder(self):
        """Abort the measurement ladder after an unsettled move without further commands."""
        cal, client, calls = self._ladder({0.05: 'unsettled'})
        with self.assertRaises(c.CalibrationError):
            cal.measure_axes('main', None)
        self.assertNotIn(('pan', 1, 0.1), calls)
        client.relative_move.assert_not_called()

    def test_overlap_loss_after_good_steps_undoes_and_stops_axis(self):
        """Undo overlap loss after successful steps and continue with the next axis."""
        cal, client, calls = self._ladder({0.1: 'no feature match'})
        cal.measure_axes('main', None)
        self.assertEqual([x for x in calls if x[0] == 'pan' and x[2] == 0.1], [('pan', 1, 0.1)])
        client.relative_move.assert_any_call(-0.1, 0.0)
        self.assertTrue(any(x[0] == 'tilt' for x in calls))

    def test_overlap_loss_on_first_step_is_fatal(self):
        """Abort calibration when the first step loses feature overlap."""
        cal, client, calls = self._ladder({0.02: 'no feature match'})
        with self.assertRaises(c.CalibrationError):
            cal.measure_axes('main', None)


if __name__ == '__main__':
    unittest.main()
