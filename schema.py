"""Versioned, dependency-free configuration contract. FOV 1 is half a frame."""
import copy
import math
import warnings

AXES = ('pan', 'tilt')
AXIS_DEFAULTS = dict(invert=False, k=1.0, deadband_fov=0.0, minimum_generic_step=0.0, table=[])
STATUS_DEFAULTS = dict(emulate=True, base_seconds=1.0, pan_seconds_per_generic_unit=3.0,
                       tilt_seconds_per_generic_unit=3.0, other_move_seconds=4.0,
                       sequential_axes=False)
PULSE_DEFAULTS = dict(min_pulse_s=0.05, max_pulse_s=5.0)


def obj(value, keys, name):
    """Check that a value is a plain dict whose keys are all allowed.

    Args:
        value: object to check; must be exactly a dict.
        keys: iterable of permitted key names.
        name: label used in the error message.

    Returns:
        The same dict, unchanged.

    Raises:
        ValueError: if value is not a dict or has a key outside keys.
    """
    if type(value) is not dict or set(value) - set(keys):
        raise ValueError('Invalid keys or object: ' + name)
    return value


def numeric(value, name, low=0, high=float('inf'), positive=False):
    """Validate a finite JSON number within a range and return it as a float.

    Args:
        value: candidate; must be an int or float (not bool) and finite.
        name: label used in error messages.
        low: inclusive lower bound (default 0).
        high: inclusive upper bound (default infinity).
        positive: if True, zero is rejected as well.

    Returns:
        float value.

    Raises:
        ValueError: if value is not a finite number or lies out of range.
    """
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('Expected finite JSON number: ' + name)
    value = float(value)
    if value < low or value > high or (positive and value == 0):
        raise ValueError('Out of range: ' + name)
    return value


def boolean(value, name):
    """Check that a value is a real boolean.

    Args:
        value: candidate; must be exactly a bool (ints are rejected).
        name: label used in the error message.

    Returns:
        The same bool.

    Raises:
        ValueError: if value is not a bool.
    """
    if type(value) is not bool:
        raise ValueError('Expected boolean: ' + name)
    return value


def axis_model(raw):
    """Validate one v2 axis calibration object and fill in defaults.

    Args:
        raw: dict with optional keys invert, k, deadband_fov, minimum_generic_step and table
            (a list of [fov, generic] pairs in -1..1 that must share signs, increase and include [0, 0]).

    Returns:
        New dict with all AXIS_DEFAULTS keys populated and values coerced (numbers to float).

    Raises:
        ValueError: if keys, types, ranges or the table shape are invalid.
    """
    obj(raw, AXIS_DEFAULTS, 'axis')
    a = {**copy.deepcopy(AXIS_DEFAULTS), **raw}
    a['invert'] = boolean(a['invert'], 'invert')
    for key in ('k', 'deadband_fov', 'minimum_generic_step'):
        a[key] = numeric(a[key], key, high=float('inf') if key == 'k' else 1)
    if type(a['table']) is not list:
        raise ValueError('Expected table array')
    table = []
    for pair in a['table']:
        if type(pair) is not list or len(pair) != 2:
            raise ValueError('Expected [fov, generic]')
        x, y = [numeric(v, 'table', -1, 1) for v in pair]
        if (x == 0) != (y == 0) or x * y < 0:
            raise ValueError('Table signs must agree')
        if table and (x <= table[-1][0] or y < table[-1][1]):
            raise ValueError('Table must increase')
        table.append([x, y])
    if table and (len(table) < 2 or [0., 0.] not in table):
        raise ValueError('Table requires origin')
    a['table'] = table
    return a


def continuous_axis(raw):
    """Validate one axis of the continuous-move model.

    Args:
        raw: dict with required fov_per_second and optional velocity (default 0.5) and offset_s (default 0).

    Returns:
        dict with float velocity, fov_per_second and offset_s.

    Raises:
        ValueError: if keys are unknown, fov_per_second is missing or a value is out of range.
    """
    obj(raw, ('velocity', 'fov_per_second', 'offset_s'), 'continuous axis')
    if 'fov_per_second' not in raw:
        raise ValueError('Missing fov_per_second')
    return dict(velocity=numeric(raw.get('velocity', .5), 'velocity', high=1, positive=True),
                fov_per_second=numeric(raw['fov_per_second'], 'fov_per_second', high=1000, positive=True),
                offset_s=numeric(raw.get('offset_s', 0), 'offset_s', high=30))


def migrate_v1(raw):
    """Preserve native command signs; reject contradictory measured direction evidence."""
    cfg = copy.deepcopy(raw)
    obj(cfg, ('version', 'read_only', 'relative_mode', 'strip_speed', 'calibration', 'continuous', 'move_status'), 'config')
    cfg['version'] = 2
    cal = cfg.setdefault('calibration', {})
    obj(cal, (*AXES, 'zoom_levels'), 'calibration')
    directions = {}
    def migrate_axis(a):
        """Convert one v1 axis object to the v2 axis shape.

        Args:
            a: v1 axis dict with optional k, deadband, minimum_step and table.

        Returns:
            v2 axis dict; a negative k or a table with opposite-signed pairs becomes invert=True, and table
            generic values are sign-flipped when inverted.

        Raises:
            ValueError: if keys are unknown or the table signs conflict.
        """
        obj(a, ('k', 'deadband', 'minimum_step', 'table'), 'v1 axis')
        table = a.get('table', [])
        k = numeric(a.get('k', 1), 'k', -float('inf'))
        signs = {x * y < 0 for x, y in table if x and y}
        if len(signs) > 1:
            raise ValueError('Conflicting table direction')
        inv = next(iter(signs)) if signs else k < 0
        return dict(invert=inv, k=abs(k), deadband_fov=a.get('deadband', 0),
                    minimum_generic_step=a.get('minimum_step', 0),
                    table=[[x, -y if inv else y] for x, y in table])
    for axis in AXES:
        old = cal.get(axis, {})
        directions[axis] = bool(old.get('table')) or old.get('k', 1) != 1
        cal[axis] = migrate_axis(old)
    oldcont = cfg.get('continuous')
    if oldcont is not None:
        obj(oldcont, ('pan_velocity', 'tilt_velocity', 'pan_units_per_second', 'tilt_units_per_second',
                      'latency_s', 'min_pulse_s', 'max_pulse_s'), 'v1 continuous')
        cont = {k: oldcont[k] for k in PULSE_DEFAULTS if k in oldcont}
        for axis in AXES:
            key = axis + '_units_per_second'
            if key not in oldcont:
                if cfg.get('relative_mode') == 'continuous':
                    raise ValueError('Missing ' + key)
                continue
            rate = numeric(oldcont[key], key, -1000, 1000)
            vel = numeric(oldcont.get(axis + '_velocity', .5), 'velocity', -1, 1)
            inv = rate * vel < 0
            if directions[axis] and inv != cal[axis]['invert']:
                if cfg.get('relative_mode') == 'continuous':
                    raise ValueError('Conflicting native/continuous direction: ' + axis)
                warnings.warn('Conflicting native/continuous direction: ' + axis, UserWarning)
            if cfg.get('relative_mode') == 'continuous':
                cal[axis]['invert'] = inv
            cont[axis] = dict(velocity=abs(vel), fov_per_second=abs(rate), offset_s=oldcont.get('latency_s', 0))
        cfg['continuous'] = cont
    ms = cfg.setdefault('move_status', {})
    for axis in AXES:
        key = axis + '_seconds_per_unit'
        if key in ms:
            ms[axis + '_seconds_per_generic_unit'] = ms.pop(key)
    levels = cal.get('zoom_levels', [])
    for level in levels:
        for axis in AXES:
            if axis in level:
                level[axis] = migrate_axis(level[axis])
            old = level.get('continuous', {})
            key = axis + '_units_per_second'
            if key in old:
                rate = numeric(old.pop(key), key, -1000, 1000)
                base = cfg['continuous'][axis]
                old[axis] = {**base, 'fov_per_second': abs(rate)}
                base_rate = oldcont[key]
                if rate * base_rate <= 0:
                    raise ValueError('Zoom direction changes: ' + axis)
    return cfg


def normalize(raw):
    """Validate a v1 or v2 config and return it as a fully defaulted v2 config.

    Args:
        raw: config dict; version 1 (or absent) is migrated first, version 2 is deep-copied.

    Returns:
        New normalized v2 config dict (read_only, relative_mode, strip_speed, calibration with zoom_levels,
        move_status and, if present, continuous); the input is not modified.

    Raises:
        ValueError: if the config is not an object, the version is unsupported or any section is invalid.
    """
    if type(raw) is not dict:
        raise ValueError('Expected config object')
    version = raw.get('version', 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError('Unsupported version')
    cfg = migrate_v1(raw) if version == 1 else copy.deepcopy(raw)
    obj(cfg, ('version', 'read_only', 'relative_mode', 'strip_speed', 'calibration', 'continuous', 'move_status'), 'config')
    cfg['read_only'] = boolean(cfg.get('read_only', True), 'read_only')
    cfg['relative_mode'] = cfg.get('relative_mode', 'native')
    # Drop the optional Speed element from forwarded RelativeMoves (the Tapo C500 crawls when it is present).
    cfg['strip_speed'] = boolean(cfg.get('strip_speed', False), 'strip_speed')
    if cfg['relative_mode'] not in ('native', 'continuous'):
        raise ValueError('relative_mode')
    rawcal = obj(cfg.get('calibration', {}), (*AXES, 'zoom_levels'), 'calibration')
    cal = {axis: axis_model(rawcal.get(axis, {})) for axis in AXES}
    ms = obj(cfg.get('move_status', {}), STATUS_DEFAULTS, 'move_status')
    cfg['move_status'] = {**STATUS_DEFAULTS, **ms}
    for k, v in cfg['move_status'].items():
        cfg['move_status'][k] = boolean(v, k) if k in ('emulate', 'sequential_axes') else numeric(v, k, high=30)
    if 'continuous' in cfg:
        rawcont = obj(cfg['continuous'], (*AXES, *PULSE_DEFAULTS), 'continuous')
        cont = {**PULSE_DEFAULTS, **rawcont}
        for k in PULSE_DEFAULTS:
            cont[k] = numeric(cont[k], k, high=30, positive=k == 'max_pulse_s')
        if cont['min_pulse_s'] > cont['max_pulse_s']:
            raise ValueError('min_pulse_s exceeds max_pulse_s')
        for axis in AXES:
            if axis in cont:
                cont[axis] = continuous_axis(cont[axis])
        cfg['continuous'] = cont
    if cfg['relative_mode'] == 'continuous' and any(a not in cfg.get('continuous', {}) for a in AXES):
        raise ValueError('Continuous mode requires both axes')
    levels = rawcal.get('zoom_levels', [])
    if type(levels) is not list:
        raise ValueError('zoom_levels')
    seen = set()
    cal['zoom_levels'] = []
    for rawlevel in levels:
        obj(rawlevel, ('zoom', *AXES, 'continuous'), 'zoom level')
        z = numeric(rawlevel['zoom'], 'zoom', high=1)
        if z in seen:
            raise ValueError('Duplicate zoom')
        seen.add(z)
        level = {'zoom': z}
        for axis in AXES:
            level[axis] = axis_model(rawlevel[axis]) if axis in rawlevel else copy.deepcopy(cal[axis])
            if level[axis]['invert'] != cal[axis]['invert']:
                raise ValueError('Zoom direction changes: ' + axis)
        if 'continuous' in rawlevel:
            obj(rawlevel['continuous'], AXES, 'zoom continuous')
            level['continuous'] = {a: continuous_axis(v) for a, v in rawlevel['continuous'].items()}
        cal['zoom_levels'].append(level)
    cfg['calibration'] = cal
    return cfg


def apply_calibration(config, artifact):
    """Replace calibration-owned sections; retain read_only, strip_speed and move_status.sequential_axes."""
    base, incoming = normalize(config), normalize(artifact)
    sequential = base['move_status']['sequential_axes']  # operator setting, not measured by calibration
    for key in ('calibration', 'move_status', 'relative_mode'):
        base[key] = incoming[key]
    base['move_status']['sequential_axes'] = sequential
    base.pop('continuous', None)
    if 'continuous' in incoming:
        base['continuous'] = incoming['continuous']
    return normalize(base)


def runtime_legacy(cfg):
    """Private adapter for the existing wire implementation; input is normalized v2."""
    out = copy.deepcopy(cfg)
    def axis(a):
        """Convert a v2 axis dict to the legacy axis shape.

        Args:
            a: normalized v2 axis dict.

        Returns:
            Legacy dict (k, deadband, minimum_step, table) with the sign folded back into k and table.
        """
        return dict(k=-a['k'] if a['invert'] else a['k'], deadband=a['deadband_fov'],
                    minimum_step=a['minimum_generic_step'],
                    table=[[x, -y if a['invert'] else y] for x, y in a['table']])
    for a in AXES:
        out['calibration'][a] = axis(cfg['calibration'][a])
    for level in out['calibration']['zoom_levels']:
        for a in AXES:
            level[a] = axis(level[a])
        level['continuous'] = {a + '_units_per_second': v['fov_per_second'] * (-1 if cfg['calibration'][a]['invert'] else 1)
                               for a, v in level.get('continuous', {}).items()}
    for a in AXES:
        out['move_status'][a + '_seconds_per_unit'] = out['move_status'].pop(a + '_seconds_per_generic_unit')
    if 'continuous' in cfg:
        cont = {k: cfg['continuous'][k] for k in PULSE_DEFAULTS}
        for a in AXES:
            if a in cfg['continuous']:
                v = cfg['continuous'][a]
                cont[a + '_velocity'] = v['velocity']
                cont[a + '_units_per_second'] = v['fov_per_second'] * (-1 if cfg['calibration'][a]['invert'] else 1)
                cont[a + '_offset_s'] = v['offset_s']
        out['continuous'] = cont
    return out


def main():
    """Explicit offline migration and calibration application."""
    import argparse
    import json
    from pathlib import Path
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('config', help='existing v1 or v2 JSON config')
    ap.add_argument('--apply', help='validated calibration artifact to replace calibration sections')
    ap.add_argument('--out', required=True, help='new v2 JSON file (existing files are not overwritten)')
    args = ap.parse_args()
    cfg = normalize(json.loads(Path(args.config).read_text()))
    if args.apply:
        cfg = apply_calibration(cfg, json.loads(Path(args.apply).read_text()))
    with open(args.out, 'x') as fh:
        json.dump(cfg, fh, indent=2, allow_nan=False)
        fh.write('\n')


if __name__ == '__main__':
    main()
