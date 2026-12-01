import copy
import json
import unittest
from pathlib import Path

import motion
import schema


class SchemaTests(unittest.TestCase):
    """Verify configuration normalization and calibration merging preserve motion contracts."""
    def test_normalization_idempotent_and_does_not_mutate(self):
        """Normalize numeric types idempotently without mutating the input configuration."""
        raw = {'version': 2, 'calibration': {'pan': {'k': 2}}}
        before = copy.deepcopy(raw)
        model = schema.normalize(raw)
        self.assertEqual(raw, before)
        self.assertEqual(model, schema.normalize(model))
        self.assertIs(type(model['calibration']['pan']['k']), float)

    def test_strict_types_and_unknown_keys(self):
        """Reject unsupported versions, unknown keys, invalid types, and invalid calibration values."""
        for raw in ({'version': True}, {'version': 3}, {'version': 2, 'typo': 1},
                    {'version': 2, 'read_only': 1}, {'version': 2, 'calibration': {'pan': {'k': '1'}}},
                    {'version': 2, 'calibration': {'pan': {'invert': 1}}},
                    {'version': 2, 'calibration': {'pan': {'k': float('nan')}}},
                    {'version': 2, 'calibration': {'pan': {'table': [[-1, 1], [0, 0], [1, -1]]}}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                schema.normalize(raw)

    def test_native_v1_wire_preserved(self):
        """Preserve legacy native motion outputs when normalizing version-one configurations."""
        for path in ('config.example.json', 'examples/tapo-c500-calibration.json'):
            old = json.loads(Path(path).read_text())
            model = schema.normalize(old)
            for axis in schema.AXES:
                a = old['calibration'][axis]
                for n in range(-200, 201):
                    x = max(-1, min(1, n / 100))
                    out = 0
                    if abs(x) > a['deadband']:
                        out = motion.lookup(a['table'], x) if a['table'] else x * a['k']
                        if out:
                            import math
                            out = math.copysign(max(abs(out), a['minimum_step']), out)
                        out = max(-1, min(1, out))
                    self.assertAlmostEqual(motion.actuate(x, model['calibration'][axis]), out)

    def test_apply_replaces_calibration_preserves_read_only(self):
        """Replace calibration axes while preserving the operator read-only setting."""
        base = schema.normalize({'version': 2, 'read_only': False, 'calibration': {'pan': {'k': 3}}})
        artifact = {'version': 2, 'calibration': {'tilt': {'invert': True}}}
        merged = schema.apply_calibration(base, artifact)
        self.assertFalse(merged['read_only'])
        self.assertEqual(merged['calibration']['pan']['k'], 1)
        self.assertTrue(merged['calibration']['tilt']['invert'])

    def test_apply_preserves_operator_motion_settings(self):
        """Merge calibrated timing while preserving operator speed and axis sequencing settings."""
        base = schema.normalize({'version': 2, 'strip_speed': True, 'move_status': {'sequential_axes': True}})
        artifact = {'version': 2, 'move_status': {'base_seconds': 2.5}}
        merged = schema.apply_calibration(base, artifact)
        self.assertTrue(merged['strip_speed'])
        self.assertTrue(merged['move_status']['sequential_axes'])
        self.assertEqual(merged['move_status']['base_seconds'], 2.5)

    def test_all_velocity_rate_inversion_combinations(self):
        """Derive inversion from velocity and rate signs while normalizing their magnitudes."""
        for velocity in (-.2, .2):
            for rate in (-.1, .1):
                model = schema.normalize({'relative_mode': 'continuous', 'continuous': {
                    'pan_velocity': velocity, 'pan_units_per_second': rate,
                    'tilt_velocity': .2, 'tilt_units_per_second': .1}})
                self.assertEqual(model['calibration']['pan']['invert'], velocity * rate < 0)
                self.assertEqual(model['continuous']['pan']['velocity'], abs(velocity))
                self.assertEqual(model['continuous']['pan']['fov_per_second'], abs(rate))

    def test_slow_rates_and_independent_offsets(self):
        """Accept very slow continuous rates and independent per-axis startup offsets."""
        model = schema.normalize({'version': 2, 'relative_mode': 'continuous', 'continuous': {
            'pan': {'fov_per_second': 1e-8, 'offset_s': .1},
            'tilt': {'fov_per_second': .3, 'offset_s': .7}}})
        self.assertEqual(model['continuous']['pan']['fov_per_second'], 1e-8)
        self.assertEqual(model['continuous']['tilt']['offset_s'], .7)


if __name__ == '__main__':
    unittest.main()
