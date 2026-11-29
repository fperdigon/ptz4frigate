"""Shared pure motion policy; no transport or clock dependencies."""
import math


def lookup(table, value):
    if value <= table[0][0]:
        return table[0][1]
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if value <= x1:
            return y0 + (value - x0) / (x1 - x0) * (y1 - y0)
    return table[-1][1]


def actuate(value, axis):
    value = max(-1., min(1., value))
    if abs(value) <= axis['deadband_fov']:
        return 0.
    out = lookup(axis['table'], value) if axis['table'] else value * axis['k']
    if out:
        out = math.copysign(max(abs(out), axis['minimum_generic_step']), out)
    out = max(-1., min(1., out))
    return -out if axis['invert'] else out


def pulse_duration(fov, rate, offset_s, minimum, maximum):
    duration = min(abs(fov) / rate + offset_s, maximum)
    return duration if duration >= minimum else 0.
