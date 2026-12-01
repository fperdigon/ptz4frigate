"""Shared pure motion policy; no transport or clock dependencies."""
import math


def lookup(table, value):
    """Interpolate a calibration value and clamp it to the table endpoints.

    Args:
        table: nonempty sequence of (float FOV, float generic displacement) pairs
            with strictly increasing FOV coordinates; one FOV unit is half a frame.
        value: float signed FOV displacement, in half-frame units.

    Returns:
        float: interpolated generic displacement or the nearest endpoint output.
    """
    if value <= table[0][0]:
        return table[0][1]
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if value <= x1:
            return y0 + (value - x0) / (x1 - x0) * (y1 - y0)
    return table[-1][1]


def actuate(value, axis):
    """Convert a signed FOV displacement into a bounded native axis command.

    Args:
        value: float signed displacement in half-frame FOV units, clamped to [-1, 1].
        axis: dict normalized axis calibration containing deadband_fov in FOV units,
            table of FOV/generic pairs, k in generic units per FOV unit,
            minimum_generic_step in generic units, and boolean invert.

    Returns:
        float: generic command in [-1, 1], zero within the deadband, with minimum
            nonzero magnitude applied before clamping and optional sign inversion.
    """
    value = max(-1., min(1., value))
    if abs(value) <= axis['deadband_fov']:
        return 0.
    out = lookup(axis['table'], value) if axis['table'] else value * axis['k']
    if out:
        out = math.copysign(max(abs(out), axis['minimum_generic_step']), out)
    out = max(-1., min(1., out))
    return -out if axis['invert'] else out


def pulse_duration(fov, rate, offset_s, minimum, maximum):
    """Compute a bounded continuous-motion pulse duration.

    Args:
        fov: float signed displacement in half-frame FOV units.
        rate: positive float motion rate in FOV units per second.
        offset_s: float nonnegative timing offset in seconds.
        minimum: float minimum usable pulse duration in seconds.
        maximum: float maximum pulse duration in seconds, at least minimum.

    Returns:
        float: duration in seconds capped at maximum, or zero below minimum.
    """
    duration = min(abs(fov) / rate + offset_s, maximum)
    return duration if duration >= minimum else 0.
