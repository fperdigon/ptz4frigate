#!/usr/bin/env python3
"""Simulated ONVIF PTZ camera for testing calibrate.py offline.

An HTTP SOAP server (plus a JPEG snapshot endpoint) on localhost. The picture is
a large textured scene viewed through a rotating pinhole camera, so tilting
produces a real perspective change. Every behaviour of interest is configurable
through SimConfig: per-axis gain curves, inversion, asymmetry, repeatability
noise, minimum-step fault, settle delay, MoveStatus flavour, zoom, and a
"no RelativeMove" camera that only does ContinuousMove.

Usage as a library (tests):
    sim = SimCamera(SimConfig(), clock=VirtualClock())
    server = SimServer(sim); server.start(); ... server.stop()
Stand-alone (real clock):  python simcam.py --port 8080
"""
import argparse
import base64
import hashlib
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Tuple

import cv2
import numpy as np

import proxy as p
from clocks import RealClock, VirtualClock  # noqa: F401

MEDIA = 'http://www.onvif.org/ver10/media/wsdl'
ERR = 'http://www.onvif.org/ver10/error'
SOAP12 = p.SOAP

# Operations the calibrator must never send. The sim records them in `forbidden`.
FORBIDDEN_OPS = {'SetPreset', 'RemovePreset', 'SetHomePosition', 'GotoHomePosition', 'SetConfiguration',
                 'SetSystemDateAndTime', 'SetUser', 'CreateUsers', 'DeleteUsers', 'SetNetworkInterfaces',
                 'SetImagingSettings', 'SystemReboot', 'SetHostname', 'SetVideoEncoderConfiguration'}

# Real Tapo C500 numbers (generic command -> shift as fraction of frame width / height).
C500_PAN = [(0.0, 0.0), (0.015, 0.0238), (0.02, 0.0309), (0.05, 0.0756), (0.1, 0.1428), (0.2, 0.2661), (0.3, 0.3976)]
C500_TILT = [(0.0, 0.0), (0.02, 0.0122), (0.1, 0.0493), (0.2, 0.1475)]


@dataclass
class SimConfig:
    """Hold every tunable behaviour of the simulated camera.

Attributes (all dataclass fields, with defaults):
    width, height: snapshot size in pixels (int).
    pan_curve, tilt_curve: ascending [(|generic|, shift), ...] calibration pairs; shift is a fraction of the frame width / height.
    pan_inverted, tilt_inverted: flip the content direction of that axis (bool).
    pan_asym, tilt_asym: scale for (+generic, -generic) moves (tuple of float).
    pan_noise, tilt_noise: (relative sigma, absolute sigma in frame fractions) repeatability noise.
    min_step: nonzero |generic| below this is refused with ter:InvalidArgVal (float).
    onset_delay: seconds from command to motion start (float).
    settle_base, settle_per_unit: motion duration is base + per_unit * |generic| (seconds).
    move_status: 'unknown' | 'real' | 'missing', the MoveStatus flavour reported by GetStatus.
    zoom, zoom_max: whether zoom exists and the magnification at zoom position 1.0.
    relative_move: False makes a camera that only does ContinuousMove (bool).
    cont_rate: frame fractions per second at velocity 1.0 for (pan, tilt).
    cont_latency: seconds before a continuous move starts (float).
    pos_k: Position units per wide-frame fraction for (pan, tilt).
    tilt_position_dead: tilt Position never changes (dead-reckoned junk) (bool).
    user, password: WS-Security credentials the sim accepts.
    presets: tokens of the presets the camera reports (tuple of str).
    seed, scene_seed: random seeds for move noise / frame noise and for the scene (int).
    frame_noise: sigma of per-frame pixel noise; 0 disables it (float).
    frame_delay: frames show the scene as it was this many seconds ago (float).
    cont_stop_coast: seconds a Stop (or Timeout) takes to bring a continuous move to rest (float).
    position_mode: 'true' | 'dead_reckoned' (Position integrates commands, not motion).
    dr_gain: dead reckoning, Position units per generic unit commanded for (pan, tilt).
    pan_to_tilt_coupling: a pan move also shifts the picture vertically by this fraction of the pan shift (float).
    lockout: after one bad login every request is refused (bool).
    """
    width: int = 640
    height: int = 360
    pan_curve: List[Tuple[float, float]] = field(default_factory=lambda: list(C500_PAN))
    tilt_curve: List[Tuple[float, float]] = field(default_factory=lambda: list(C500_TILT))
    pan_inverted: bool = False
    tilt_inverted: bool = False
    pan_asym: Tuple[float, float] = (1.0, 1.0)    # scale for (+generic, -generic)
    tilt_asym: Tuple[float, float] = (1.0, 1.0)
    pan_noise: Tuple[float, float] = (0.01, 0.0)  # (relative sigma, absolute sigma in frame fractions)
    tilt_noise: Tuple[float, float] = (0.01, 0.0)
    min_step: float = 0.0                         # nonzero |generic| below this -> ter:InvalidArgVal
    onset_delay: float = 0.15                     # command -> motion starts
    settle_base: float = 0.8                      # motion duration = base + per_unit * |generic|
    settle_per_unit: float = 1.5
    move_status: str = 'unknown'                  # 'unknown' | 'real' | 'missing'
    zoom: bool = False
    zoom_max: float = 4.0                         # magnification at zoom position 1.0
    relative_move: bool = True
    cont_rate: Tuple[float, float] = (0.8, 0.5)   # frame fractions per second at velocity 1.0
    cont_latency: float = 0.25
    pos_k: Tuple[float, float] = (0.5, 0.5)       # Position units per wide-frame fraction
    tilt_position_dead: bool = False              # tilt Position never changes (dead-reckoned junk)
    user: str = 'admin'
    password: str = 'sim-secret'
    presets: Tuple[str, ...] = ('1',)
    seed: int = 1
    frame_noise: float = 1.5
    scene_seed: int = 7
    frame_delay: float = 0.0                      # frames show the scene as it was this many seconds ago
    cont_stop_coast: float = 0.0                  # a Stop (or Timeout) takes this long to bring a continuous move to rest
    position_mode: str = 'true'                   # 'true' | 'dead_reckoned' (Position integrates commands, not motion)
    dr_gain: Tuple[float, float] = (0.5, 0.5)     # dead reckoning: Position units per generic unit commanded
    pan_to_tilt_coupling: float = 0.0             # a pan move also shifts the picture vertically by this fraction
    lockout: bool = True                          # after one bad login every request is refused


_SCENES: Dict[int, np.ndarray] = {}
_SCENE_LOCK = threading.Lock()
BIG_W, BIG_H = 4096, 2560


def make_scene(seed):
    """Build (or load from cache) the large textured scene the sim camera looks at.

    The scene is made of colour blobs, many shapes and some text, so it is ORB-friendly.

    Args:
        seed: int random seed; the scene is deterministic per seed.

    Returns:
        numpy uint8 BGR array of shape (BIG_H, BIG_W, 3), shared (not copied) between callers.

    Side effects: memoises the scene in the module cache under a lock; reads and writes a .npy copy in the temp
        dir (generating takes seconds), ignoring OS errors on both.
    """
    with _SCENE_LOCK:
        if seed in _SCENES:
            return _SCENES[seed]
        # Generating the scene takes seconds; keep a copy in the temp dir (deterministic per seed and version).
        cache = os.path.join(tempfile.gettempdir(), 'onvif-fov-sim-scene-v1-%d-%dx%d.npy' % (seed, BIG_W, BIG_H))
        try:
            _SCENES[seed] = np.load(cache)
            return _SCENES[seed]
        except (OSError, ValueError):
            pass
        rng = np.random.RandomState(seed)
        img = np.zeros((BIG_H, BIG_W, 3), np.float32)
        for div, amp in ((64, 70.0), (16, 50.0), (4, 25.0)):
            small = rng.rand(BIG_H // div, BIG_W // div, 3).astype(np.float32)
            img += cv2.resize(small, (BIG_W, BIG_H), interpolation=cv2.INTER_CUBIC) * amp
        img = np.clip(img + 40, 0, 255).astype(np.uint8)
        for _ in range(9000):
            x, y = int(rng.randint(0, BIG_W)), int(rng.randint(0, BIG_H))
            col = tuple(int(c) for c in rng.randint(0, 256, 3))
            size = int(rng.randint(6, 70))
            kind = rng.randint(0, 4)
            if kind == 0:
                cv2.rectangle(img, (x, y), (x + size, y + int(size * rng.uniform(0.3, 1.5))), col, -1)
            elif kind == 1:
                cv2.circle(img, (x, y), size // 2 + 2, col, -1)
            elif kind == 2:
                cv2.line(img, (x, y), (x + int(rng.randint(-size, size)), y + int(rng.randint(-size, size))), col, 2)
            else:
                cv2.putText(img, str(rng.randint(0, 9999)), (x, y), cv2.FONT_HERSHEY_SIMPLEX, size / 40.0, col, 2)
        img = cv2.GaussianBlur(img, (0, 0), 0.8)
        _SCENES[seed] = img
        try:
            tmp = cache + '.%d.tmp' % os.getpid()
            np.save(tmp, img)
            os.replace(tmp + '.npy' if not tmp.endswith('.npy') else tmp, cache)
        except OSError:
            pass
        return img


_NOISE: Dict[tuple, tuple] = {}


def noise_bank(width, height, sigma, frames=8):
    """Return shared noise frames, since drawing them per camera costs seconds.

    Args:
        width: int frame width in pixels.
        height: int frame height in pixels.
        sigma: float standard deviation of the Gaussian noise.
        frames: int number of noise frames to generate (default 8).

    Returns:
        Tuple (positive, negative) of lists of uint8 3-channel frames; the positive list holds the clipped
        positive part of the noise and the negative list the clipped negated part.

    Side effects: caches the result per (width, height, sigma) in a module-level dict.
    """
    key = (width, height, sigma)
    if key not in _NOISE:
        n = np.rint(np.random.RandomState(4242).randn(frames, height, width) * sigma)
        pos = np.clip(n, 0, 255).astype(np.uint8)
        neg = np.clip(-n, 0, 255).astype(np.uint8)
        _NOISE[key] = ([cv2.merge([f, f, f]) for f in pos], [cv2.merge([f, f, f]) for f in neg])
    return _NOISE[key]


class Axis:
    """One scalar axis with smooth-step moves or an open-ended continuous run.

    Attributes:
        mode: 'ease' (smooth-step to target) or 'cont' (constant rate until stopped).
        p0: position when the current move began.
        target: end position of an ease move.
        t0, t1: start and end times of the current move.
        rate: continuous rate in position units per second.
        stop_t: continuous only, when Stop / Timeout arrived (None while running).
        coast: continuous only, keeps moving this long after stop_t (stop dynamics).

    Args:
        p0: float initial position (default 0.0).
    """

    def __init__(self, p0=0.0):
        """Create an idle axis resting at a position.

        Args:
            p0: float initial position (default 0.0).

        Returns:
            None.
        """
        self.mode, self.p0, self.target = 'ease', p0, p0
        self.t0 = self.t1 = 0.0
        self.rate = 0.0
        self.stop_t = None   # continuous: when Stop / Timeout arrived
        self.coast = 0.0     # continuous: keeps moving this long after stop_t (stop dynamics)

    def pos(self, t):
        """Return the axis position at a time.

        Args:
            t: float time in clock seconds.

        Returns:
            float position: p0 before the move starts, the smooth-step interpolation (ease mode) or
            p0 + rate * elapsed (cont mode, elapsed capped at the stop time plus coast).
        """
        if self.mode == 'ease':
            if t <= self.t0:
                return self.p0
            if t >= self.t1:
                return self.target
            u = (t - self.t0) / (self.t1 - self.t0)
            return self.p0 + (self.target - self.p0) * u * u * (3 - 2 * u)
        if t <= self.t0:
            return self.p0
        return self.p0 + self.rate * (min(t, self.end()) - self.t0)

    def end(self):
        """Return the time at which a continuous run ends.

        Returns:
            float stop_t + coast, or infinity while no stop has been received.
        """
        return float('inf') if self.stop_t is None else self.stop_t + self.coast

    def final(self, t):
        """Return where the axis will rest or is now.

        Args:
            t: float time in clock seconds.

        Returns:
            float target for an ease move, otherwise the current position at t.
        """
        return self.target if self.mode == 'ease' else self.pos(t)

    def moving(self, t):
        """Tell whether the axis is in motion at a time.

        Args:
            t: float time in clock seconds.

        Returns:
            bool True if inside an ease move's (t0, t1) window or before a continuous run ends.
        """
        if self.mode == 'ease':
            return self.t0 < t < self.t1
        return t < self.end()

    def move_to(self, now, target, onset, dur):
        """Start a smooth-step move from the current position to a target.

        Args:
            now: float current time in seconds.
            target: float destination position.
            onset: float seconds before motion begins.
            dur: float move duration in seconds (floored at 1e-6).

        Returns:
            None.

        Side effects: switches the axis to ease mode and overwrites p0, target, t0 and t1.
        """
        self.p0 = self.pos(now)
        self.mode, self.target = 'ease', target
        self.t0 = now + onset
        self.t1 = self.t0 + max(dur, 1e-6)

    def start_cont(self, now, rate, latency, timeout=None, coast=0.0):
        """Start an open-ended run at a constant rate; `timeout` (camera-side, from receipt) schedules the stop by itself.

        Args:
            now: float current time in seconds.
            rate: float position units per second (signed).
            latency: float seconds before motion begins.
            timeout: float seconds from receipt after which the run stops by itself, or None for no timeout.
            coast: float seconds the axis keeps moving after the stop time (default 0.0).

        Returns:
            None.

        Side effects: mutates the axis. If it is already running continuously at the same rate, only the stop
            time is updated (another axis' update: the motor is not restarted); otherwise the run restarts
            from the current position.
        """
        self.coast = coast
        if self.mode == 'cont' and self.rate == rate and self.moving(now):
            self.stop_t = None if timeout is None else now + timeout   # another axis' update: motor not restarted
            return
        self.p0 = self.pos(now)
        self.mode, self.rate = 'cont', rate
        self.stop_t = None if timeout is None else now + timeout
        self.t0 = now + latency

    def stop(self, now, coast=0.0):
        """Stop the axis, either immediately or by decelerating for a coast time.

        Args:
            now: float current time in seconds.
            coast: float seconds a running continuous move keeps its rate after the stop (default 0.0).

        Returns:
            None.

        Side effects: with coast > 0 on a running continuous move it records stop_t and coast (the axis
            decelerates, keeping its rate, for `coast` seconds); otherwise it freezes in ease mode at the
            current position.
        """
        if self.mode == 'cont' and self.moving(now) and (self.stop_t is None or now < self.stop_t) and coast > 0:
            self.stop_t, self.coast = now, coast   # decelerates (keeps its rate) for `coast` seconds
            return
        cur = self.pos(now)
        self.mode, self.p0, self.target = 'ease', cur, cur
        self.t0 = self.t1 = now


def curve_value(table, g):
    """Map a command magnitude to an image shift with a piecewise-linear table; linear extrapolation past the last point.

    Args:
        table: ascending [(|generic|, shift), ...] pairs, at least 2 entries.
        g: float generic command; only its absolute value is used.

    Returns:
        float shift (fraction of the frame) interpolated from the table, or extrapolated along the last segment.
    """
    g = abs(g)
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if g <= x1:
            return y0 + (g - x0) / (x1 - x0) * (y1 - y0)
    (x0, y0), (x1, y1) = table[-2], table[-1]
    return y1 + (g - x1) * (y1 - y0) / (x1 - x0)


def verify_wsse(root, user, password):
    """Check a WS-Security UsernameToken PasswordDigest independently (SHA-1 of nonce + created + password).

    Args:
        root: parsed SOAP envelope root element (ElementTree).
        user: str expected username.
        password: str expected password.

    Returns:
        bool True if the first UsernameToken is complete and its username and digest match, else False
        (also False when any token element is missing or the nonce is not valid base64).
    """
    ns = root.tag[1:].split('}')[0]
    tokens = root.findall(f'./{{{ns}}}Header/{{{p.WSSE}}}Security/{{{p.WSSE}}}UsernameToken')
    try:
        t = tokens[0]
        name = t.find(p.q(p.WSSE, 'Username')).text
        digest = t.find(p.q(p.WSSE, 'Password')).text
        nonce = base64.b64decode(t.find(p.q(p.WSSE, 'Nonce')).text)
        created = t.find(p.q(p.WSU, 'Created')).text
    except (IndexError, AttributeError, ValueError):
        return False
    expected = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return name == user and digest == expected


class SimFault(Exception):
    """Signal a SOAP fault that the simulated camera should return to the client.

    Attributes:
        code: SOAP fault code string ('Sender' or 'Receiver').
        subcodes: list of subcode strings such as 'ter:InvalidArgVal'.
        reason: human-readable reason text.
        http: HTTP status to answer with.

    Args:
        code: str SOAP fault code.
        subcodes: list of str nested subcodes, outermost first.
        reason: str reason text.
        http: int HTTP status (default 400).
    """
    def __init__(self, code, subcodes, reason, http=400):
        """Create a fault carrying its SOAP code, subcodes, reason and HTTP status.

        Args:
            code: str SOAP fault code.
            subcodes: list of str nested subcodes, outermost first.
            reason: str reason text, also used as the exception message.
            http: int HTTP status (default 400).

        Returns:
            None.
        """
        Exception.__init__(self, reason)
        self.code, self.subcodes, self.reason, self.http = code, subcodes, reason, http


def c500_profile(**overrides):
    """Build the regression SimConfig of the real Tapo C500 (examples/tapo-c500-NOTES.md).

    Tilt is inverted with a noisy plateau of about 0.016 FOV for generic steps up to 0.05, upward moves are
    weaker than downward ones, and pan moves drag the picture vertically a little.

    Args:
        **overrides: SimConfig field values that replace the profile's settings.

    Returns:
        SimConfig with the C500 settings plus the overrides.
    """
    cfg = dict(tilt_inverted=True,
               tilt_curve=[(0.0, 0.0), (0.015, 0.0081), (0.02, 0.0082), (0.05, 0.0083), (0.1, 0.0427), (0.2, 0.1436), (0.3, 0.2509)],
               tilt_noise=(0.04, 0.004), tilt_asym=(1.0, 0.85), pan_to_tilt_coupling=0.03, settle_base=1.8, settle_per_unit=3.0)
    cfg.update(overrides)
    return SimConfig(**cfg)


class SimCamera:
    """Simulated ONVIF PTZ camera: physics, rendering and SOAP operation handlers.

    Attributes:
        cfg: SimConfig in use.
        clock: clock object providing now().
        pan, tilt, zoom: Axis instances.
        scene: the large scene image the camera views.
        home: (pan, tilt, zoom) position GotoPreset returns to.
        lock: RLock guarding request handling and frame noise.
        ops: list of (time, op) for every request parsed.
        commands: list of (time, op) for motion commands.
        forbidden: names of forbidden operations received.
        auth_failures, locked, requests_total: authentication and request counters / lockout flag.
        snapshot_url: URL reported by GetSnapshotUri (set by SimServer).
        capture_time: time of the last rendered frame.
        dr, dr_runs: dead-reckoned Position totals and in-flight continuous runs.

    Args:
        cfg: SimConfig, or None for the defaults.
        clock: clock with now(), or None for a RealClock.
    """
    def __init__(self, cfg=None, clock=None):
        """Create a camera at rest with empty logs.

        Args:
            cfg: SimConfig, or None for the defaults.
            clock: clock with now(), or None for a RealClock.

        Returns:
            None.

        Side effects: builds (or loads) the shared scene via make_scene.
        """
        self.cfg = cfg or SimConfig()
        self.clock = clock or RealClock()
        self.rng = np.random.RandomState(self.cfg.seed)
        self.frame_rng = np.random.RandomState(self.cfg.seed + 1000)
        self.pan, self.tilt, self.zoom = Axis(), Axis(), Axis()
        self.scene = make_scene(self.cfg.scene_seed)
        self.home = (0.0, 0.0, 0.0)
        self.lock = threading.RLock()
        self.ops: List[Tuple[float, str]] = []
        self.commands: List[Tuple[float, str]] = []   # (virtual time, op) for motion commands
        self.forbidden: List[str] = []
        self.auth_failures = 0
        self.locked = False
        self.requests_total = 0
        self.snapshot_url = ''
        self.capture_time = None
        self._warp_cache = None
        self.dr = [0.0, 0.0]            # dead-reckoned Position (relative moves)
        self.dr_runs = {}               # axis -> (start, velocity); integrated until Stop / Timeout

    # ----- physics -----
    def mag(self, t=None):
        """Return the zoom magnification at a time.

        Args:
            t: float time in clock seconds, or None for the clock's current time.

        Returns:
            float magnification, 1.0 at zoom position 0 up to cfg.zoom_max at zoom position 1.
        """
        t = self.clock.now() if t is None else t
        return 1.0 + self.zoom.pos(t) * (self.cfg.zoom_max - 1.0)

    def true_shift(self, axis, generic, mag=1.0):
        """Return the noise-free image shift of the image centre as a fraction of the frame, signed in the content direction Frigate expects (+ = camera right/up).

        Args:
            axis: str 'pan' or 'tilt'.
            generic: float generic command, signed.
            mag: float zoom magnification multiplier (default 1.0).

        Returns:
            float signed shift; 0.0 when generic is 0. Uses the axis curve, asymmetry and inversion.
        """
        c = self.cfg
        table, asym, inv = (c.pan_curve, c.pan_asym, c.pan_inverted) if axis == 'pan' else (c.tilt_curve, c.tilt_asym, c.tilt_inverted)
        if generic == 0:
            return 0.0
        mag_shift = curve_value(table, generic) * asym[0 if generic > 0 else 1] * mag
        return math.copysign(mag_shift, generic) * (-1 if inv else 1)

    def true_fov(self, axis, generic, mag=1.0):
        """Return the noise-free field-of-view change for a command.

        Args:
            axis: str 'pan' or 'tilt'.
            generic: float generic command, signed.
            mag: float zoom magnification multiplier (default 1.0).

        Returns:
            float FOV fraction, twice the true image shift.
        """
        return 2.0 * self.true_shift(axis, generic, mag)

    def _noisy_shift(self, axis, generic):
        """Return the image shift for a command with repeatability noise applied.

        Args:
            axis: str 'pan' or 'tilt'.
            generic: float generic command, signed.

        Returns:
            float shift: the true shift scaled by relative noise plus absolute noise. The axis state is angular
            (wide-frame units); zoom scales the image at render time.

        Side effects: draws from the camera's move RNG.
        """
        c = self.cfg
        rel, ab = c.pan_noise if axis == 'pan' else c.tilt_noise
        s = self.true_shift(axis, generic)   # axis state is angular (wide-frame units); zoom scales the image at render time
        return s * (1 + rel * self.rng.randn()) + ab * self.rng.randn()

    def settle_duration(self, gp, gt):
        """Return how long a relative move takes to settle.

        Args:
            gp: float pan generic command.
            gt: float tilt generic command.

        Returns:
            float seconds, settle_base + settle_per_unit * the larger absolute command.
        """
        return self.cfg.settle_base + self.cfg.settle_per_unit * max(abs(gp), abs(gt))

    def state(self, t=None):
        """Return the axis positions at a time.

        Args:
            t: float time in clock seconds, or None for the clock's current time.

        Returns:
            Tuple (pan, tilt, zoom) of float positions.
        """
        t = self.clock.now() if t is None else t
        return self.pan.pos(t), self.tilt.pos(t), self.zoom.pos(t)

    def render(self):
        """Render the camera's current view as a BGR frame.

        Returns:
            numpy uint8 array (height, width, 3): the scene warped by the pan/tilt/zoom state at
            now - frame_delay, plus per-frame noise. The warp is cached while the state is unchanged.

        Side effects: sets capture_time and updates the warp cache.
        """
        c = self.cfg
        t = self.clock.now() - c.frame_delay
        self.capture_time = t
        ax, ay, z = self.state(t)
        m = 1.0 + z * (c.zoom_max - 1.0)
        w, h = c.width, c.height
        key = (ax, ay, z)
        cached = self._warp_cache
        if cached is not None and cached[0] == key:
            frame = cached[1]
            return self._add_noise(frame)
        f1 = float(w)
        th, ph = math.atan(ax), math.atan(ay * h / w)
        ry = np.array([[math.cos(th), 0, math.sin(th)], [0, 1, 0], [-math.sin(th), 0, math.cos(th)]])
        rx = np.array([[1, 0, 0], [0, math.cos(ph), -math.sin(ph)], [0, math.sin(ph), math.cos(ph)]])
        kv = np.array([[f1 * m, 0, w / 2.0], [0, f1 * m, h / 2.0], [0, 0, 1.0]])
        kb = np.array([[f1, 0, BIG_W / 2.0], [0, f1, BIG_H / 2.0], [0, 0, 1.0]])
        hm = kb @ rx @ ry @ np.linalg.inv(kv)
        frame = cv2.warpPerspective(self.scene, hm, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                    borderMode=cv2.BORDER_REFLECT)
        self._warp_cache = (key, frame)
        return self._add_noise(frame)

    def _add_noise(self, frame):
        """Add per-frame pixel noise to a rendered frame.

        Args:
            frame: numpy uint8 BGR frame.

        Returns:
            The frame with a randomly chosen shared noise frame added and subtracted, or the input unchanged
            when cfg.frame_noise is 0.

        Side effects: draws from the frame RNG under the camera lock.
        """
        c = self.cfg
        if c.frame_noise:
            with self.lock:
                bank = noise_bank(c.width, c.height, c.frame_noise)
                i = self.frame_rng.randint(0, len(bank[0]))
            frame = cv2.subtract(cv2.add(frame, bank[0][i]), bank[1][i])
        return frame

    def jpeg(self):
        """Return the current view as a JPEG snapshot.

        Returns:
            bytes of a quality-92 JPEG of render().

        Side effects: renders a frame (updates capture_time and the warp cache).
        """
        ok, buf = cv2.imencode('.jpg', self.render(), [cv2.IMWRITE_JPEG_QUALITY, 92])
        return buf.tobytes()

    # ----- SOAP -----
    def verify(self, root):
        """Check the WS-Security credentials of a request against the configured user.

        Args:
            root: parsed SOAP envelope root element.

        Returns:
            bool True if the UsernameToken digest is valid for cfg.user and cfg.password.
        """
        return verify_wsse(root, self.cfg.user, self.cfg.password)

    def handle(self, data):
        """Handle one SOAP request and return the reply.

        Args:
            data: bytes of the request body.

        Returns:
            Tuple (http_status, xml_bytes): 200 with the operation response, or the fault status with a SOAP
            fault envelope (not authorised, forbidden or unimplemented op, or an op-raised SimFault).

        Raises:
            Parse errors from p.parse on a malformed body propagate (only SimFault is caught).

        Side effects: under the camera lock, counts the request, logs the op, counts authentication failures
            (setting locked when cfg.lockout), records forbidden ops and runs the matching op_* handler,
            which may move axes.
        """
        with self.lock:
            self.requests_total += 1
            now = self.clock.now()
            try:
                root = p.parse(data)
                body = root.find(p.q(SOAP12, 'Body'))
                op = p.local(body[0].tag)
                self.ops.append((now, op))
                if self.locked or not self.verify(root):
                    self.auth_failures += 1
                    if self.cfg.lockout:
                        self.locked = True
                    raise SimFault('Sender', ['ter:NotAuthorized'], 'Sender not Authorized', 400)
                if op in FORBIDDEN_OPS:
                    self.forbidden.append(op)
                    raise SimFault('Receiver', ['ter:ActionNotSupported'], 'forbidden op ' + op)
                fn = getattr(self, 'op_' + op, None)
                if fn is None:
                    raise SimFault('Receiver', ['ter:ActionNotSupported'], 'not implemented ' + op)
                return 200, self._envelope(fn(body[0], now))
            except SimFault as f:
                return f.http, self._fault(f)

    @staticmethod
    def _envelope(inner):
        """Wrap an XML fragment in a SOAP 1.2 envelope.

        Args:
            inner: str XML placed inside the Body.

        Returns:
            bytes of the complete UTF-8 envelope with XML declaration.
        """
        return ('<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="%s"><s:Body>%s</s:Body></s:Envelope>' % (SOAP12, inner)).encode()

    def _fault(self, f):
        """Serialise a SimFault as a SOAP fault envelope.

        Args:
            f: SimFault to render.

        Returns:
            bytes of the envelope with nested Subcode elements and the ter: namespace declared on the root.
        """
        sub = ''
        for code in reversed(f.subcodes):
            sub = '<s:Subcode><s:Value>%s</s:Value>%s</s:Subcode>' % (code, sub)
        return self._envelope('<s:Fault><s:Code><s:Value>s:%s</s:Value>%s</s:Code><s:Reason><s:Text xml:lang="en">%s</s:Text></s:Reason></s:Fault>' % (f.code, sub, f.reason)).replace(
            b'<s:Envelope ', ('<s:Envelope xmlns:ter="%s" ' % ERR).encode(), 1)

    def dead_reckoned(self, now):
        """Return the dead-reckoned Position, which integrates commands instead of real motion.

        Args:
            now: float current time in seconds.

        Returns:
            Tuple (pan, tilt) of float Position values: settled totals plus any in-flight continuous run.
        """
        out = []
        for i, axis in enumerate(('pan', 'tilt')):
            total = self.dr[i]
            if axis in self.dr_runs:
                start, velocity, end = self.dr_runs[axis]
                total += velocity * self.cfg.dr_gain[i] * max(0.0, min(now, end if end is not None else now) - start)
            out.append(total)
        return tuple(out)

    def _settle_runs(self, now):
        """Fold the in-flight continuous runs into the dead-reckoned totals.

        Args:
            now: float current time in seconds.

        Returns:
            None.

        Side effects: pops every entry of dr_runs and adds its integrated distance to dr.
        """
        for i, axis in enumerate(('pan', 'tilt')):
            if axis in self.dr_runs:
                start, velocity, end = self.dr_runs.pop(axis)
                self.dr[i] += velocity * self.cfg.dr_gain[i] * max(0.0, min(now, end if end is not None else now) - start)

    def _vec(self, el, path):
        """Read an x/y vector attribute pair from a child element.

        Args:
            el: XML element to search.
            path: ElementTree path of the child holding x and y attributes.

        Returns:
            Tuple (x, y) of float (missing attributes read as 0), or None when the child is absent.
        """
        v = el.find(path)
        if v is None:
            return None
        return float(v.get('x', 0)), float(v.get('y', 0))

    # ops
    def op_GetStatus(self, el, now):
        """Answer GetStatus with the current Position and MoveStatus.

        Args:
            el: request body element (unused).
            now: float current time in seconds.

        Returns:
            str GetStatusResponse XML. Position is true, dead-reckoned, or has a dead tilt per cfg; Zoom is
            included only when cfg.zoom; MoveStatus is omitted ('missing'), UNKNOWN, or MOVING/IDLE ('real').
        """
        ax, ay, z = self.state(now)
        c = self.cfg
        pos_p, pos_t = ax * c.pos_k[0], 0.0 if c.tilt_position_dead else ay * c.pos_k[1]
        if c.position_mode == 'dead_reckoned':
            pos_p, pos_t = self.dead_reckoned(now)
        zoom = '<tt:Zoom x="%.5f"/>' % z if c.zoom else ''
        ms = ''
        if c.move_status != 'missing':
            moving = c.move_status == 'real' and (self.pan.moving(now) or self.tilt.moving(now))
            word = 'UNKNOWN' if c.move_status == 'unknown' else ('MOVING' if moving else 'IDLE')
            ms = '<tt:MoveStatus><tt:PanTilt>%s</tt:PanTilt></tt:MoveStatus>' % word
        return ('<tptz:GetStatusResponse xmlns:tptz="%s" xmlns:tt="%s"><tptz:PTZStatus><tt:Position><tt:PanTilt x="%.5f" y="%.5f"/>%s</tt:Position>%s'
                '<tt:UtcTime>2026-11-29T10:00:00Z</tt:UtcTime></tptz:PTZStatus></tptz:GetStatusResponse>') % (
                    p.PTZ, p.TT, pos_p, pos_t, zoom, ms)

    def op_GetPresets(self, el, now):
        """Answer GetPresets with the configured presets.

        Args:
            el: request body element (unused).
            now: float current time in seconds (unused).

        Returns:
            str GetPresetsResponse XML listing each token in cfg.presets as "preset<token>".
        """
        presets = ''.join('<tptz:Preset token="%s"><tt:Name>preset%s</tt:Name></tptz:Preset>' % (t, t) for t in self.cfg.presets)
        return '<tptz:GetPresetsResponse xmlns:tptz="%s" xmlns:tt="%s">%s</tptz:GetPresetsResponse>' % (p.PTZ, p.TT, presets)

    def op_GetNodes(self, el, now):
        """Answer GetNodes with the supported PTZ spaces.

        Args:
            el: request body element (unused).
            now: float current time in seconds (unused).

        Returns:
            str GetNodesResponse XML; the relative translation space is present only when cfg.relative_move
            and the absolute zoom space only when cfg.zoom.
        """
        c = self.cfg
        rel = ('<tt:RelativePanTiltTranslationSpace><tt:URI>%s</tt:URI></tt:RelativePanTiltTranslationSpace>' % p.GENERIC) if c.relative_move else ''
        z = ('<tt:AbsoluteZoomPositionSpace><tt:URI>http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace</tt:URI></tt:AbsoluteZoomPositionSpace>') if c.zoom else ''
        return ('<tptz:GetNodesResponse xmlns:tptz="%s" xmlns:tt="%s"><tptz:PTZNode token="node1"><tt:Name>node</tt:Name><tt:SupportedPTZSpaces>'
                '<tt:AbsolutePanTiltPositionSpace><tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace</tt:URI></tt:AbsolutePanTiltPositionSpace>%s'
                '<tt:ContinuousPanTiltVelocitySpace><tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace</tt:URI></tt:ContinuousPanTiltVelocitySpace>%s'
                '</tt:SupportedPTZSpaces></tptz:PTZNode></tptz:GetNodesResponse>') % (p.PTZ, p.TT, z, rel)

    def op_GetProfiles(self, el, now):
        """Answer GetProfiles with a single fixed profile.

        Args:
            el: request body element (unused).
            now: float current time in seconds (unused).

        Returns:
            str GetProfilesResponse XML with profile token "profile_1".
        """
        return '<trt:GetProfilesResponse xmlns:trt="%s"><trt:Profiles token="profile_1" fixed="true"/></trt:GetProfilesResponse>' % MEDIA

    def op_GetSnapshotUri(self, el, now):
        """Answer GetSnapshotUri with the snapshot URL.

        Args:
            el: request body element (unused).
            now: float current time in seconds (unused).

        Returns:
            str GetSnapshotUriResponse XML containing snapshot_url.
        """
        return ('<trt:GetSnapshotUriResponse xmlns:trt="%s" xmlns:tt="%s"><trt:MediaUri><tt:Uri>%s</tt:Uri></trt:MediaUri></trt:GetSnapshotUriResponse>'
                % (MEDIA, p.TT, self.snapshot_url))

    def _note_cmd(self, now, op):
        """Record a motion command.

        Args:
            now: float time of the command in seconds.
            op: str operation name.

        Returns:
            None.

        Side effects: appends (now, op) to commands.
        """
        self.commands.append((now, op))

    def op_RelativeMove(self, el, now):
        """Handle RelativeMove by easing the axes by a noisy shift.

        Args:
            el: request body element holding Translation/PanTilt.
            now: float current time in seconds.

        Returns:
            str RelativeMoveResponse XML.

        Raises:
            SimFault: ActionNotSupported if cfg.relative_move is False; InvalidArgVal if the translation is
                missing, any component exceeds 1.0 in magnitude, or a nonzero one is below cfg.min_step.

        Side effects: records the command, adds to the dead-reckoned totals and starts ease moves on pan
            and/or tilt (pan also nudges tilt by cfg.pan_to_tilt_coupling when tilt is not commanded).
        """
        c = self.cfg
        self._note_cmd(now, 'RelativeMove')
        if not c.relative_move:
            raise SimFault('Receiver', ['ter:ActionNotSupported'], 'RelativeMove not supported')
        v = self._vec(el, f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt')
        if v is None:
            raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'missing translation')
        gp, gt = v
        for g in (gp, gt):
            if abs(g) > 1.0 or (g != 0 and abs(g) < c.min_step):
                raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'Invalid argument value')
        dur = self.settle_duration(gp, gt)
        self.dr[0] += gp * c.dr_gain[0]
        self.dr[1] += gt * c.dr_gain[1]
        if gp:
            sh = self._noisy_shift('pan', gp)
            self.pan.move_to(now, self.pan.final(now) + sh, c.onset_delay, dur)
            if c.pan_to_tilt_coupling and not gt:
                self.tilt.move_to(now, self.tilt.final(now) + sh * c.pan_to_tilt_coupling, c.onset_delay, dur)
        if gt:
            sh = self._noisy_shift('tilt', gt)
            self.tilt.move_to(now, self.tilt.final(now) + sh, c.onset_delay, dur)
        return '<tptz:RelativeMoveResponse xmlns:tptz="%s"/>' % p.PTZ

    def op_ContinuousMove(self, el, now):
        """Handle ContinuousMove by starting open-ended runs on the axes.

        Args:
            el: request body element holding Velocity/PanTilt and an optional Timeout (ISO 8601 "PT<n>S").
            now: float current time in seconds.

        Returns:
            str ContinuousMoveResponse XML.

        Raises:
            SimFault: InvalidArgVal for a missing velocity, a malformed Timeout or a velocity above 1.0.

        Side effects: records the command, folds earlier dead-reckoned runs, starts continuous runs on pan
            and tilt (rate scaled by cfg.cont_rate, inversion, latency and stop coast) and tracks them in
            dr_runs.
        """
        c = self.cfg
        self._note_cmd(now, 'ContinuousMove')
        v = self._vec(el, f'{{{p.PTZ}}}Velocity/{{{p.TT}}}PanTilt')
        if v is None:
            raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'missing velocity')
        timeout = el.findtext(f'{{{p.PTZ}}}Timeout')
        seconds = None
        if timeout:
            m = re.fullmatch(r'PT(\d+(?:\.\d+)?)S', timeout.strip())
            if not m:
                raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'bad Timeout')
            seconds = float(m.group(1))
        self._settle_runs(now)
        for i, (name, axis, vel, rate, inv) in enumerate((('pan', self.pan, v[0], c.cont_rate[0], c.pan_inverted),
                                                       ('tilt', self.tilt, v[1], c.cont_rate[1], c.tilt_inverted))):
            if abs(vel) > 1.0:
                raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'bad velocity')
            axis.start_cont(now, vel * rate * (-1 if inv else 1), c.cont_latency, seconds, c.cont_stop_coast)
            if vel:
                self.dr_runs[name] = (now, vel, None if seconds is None else now + seconds)
        return '<tptz:ContinuousMoveResponse xmlns:tptz="%s"/>' % p.PTZ

    def op_Stop(self, el, now):
        """Handle Stop by halting pan and tilt.

        Args:
            el: request body element (unused).
            now: float current time in seconds.

        Returns:
            str StopResponse XML.

        Side effects: records the command, folds dead-reckoned runs and stops both axes (with
            cfg.cont_stop_coast deceleration for continuous moves).
        """
        self._note_cmd(now, 'Stop')
        self._settle_runs(now)
        self.pan.stop(now, self.cfg.cont_stop_coast)
        self.tilt.stop(now, self.cfg.cont_stop_coast)
        return '<tptz:StopResponse xmlns:tptz="%s"/>' % p.PTZ

    def op_GotoPreset(self, el, now):
        """Handle GotoPreset by easing all axes to the home position.

        Args:
            el: request body element holding PresetToken.
            now: float current time in seconds.

        Returns:
            str GotoPresetResponse XML.

        Raises:
            SimFault: NoToken if the token is not in cfg.presets.

        Side effects: records the command and starts ease moves on pan, tilt and zoom toward home, with a
            duration growing with the distance.
        """
        self._note_cmd(now, 'GotoPreset')
        token = el.findtext(f'{{{p.PTZ}}}PresetToken')
        if token not in self.cfg.presets:
            raise SimFault('Sender', ['ter:InvalidArgs', 'ter:NoToken'], 'No such preset')
        hp, ht, hz = self.home
        dur = 1.0 + 1.5 * (abs(hp - self.pan.final(now)) + abs(ht - self.tilt.final(now)))
        self.pan.move_to(now, hp, self.cfg.onset_delay, dur)
        self.tilt.move_to(now, ht, self.cfg.onset_delay, dur)
        self.zoom.move_to(now, hz, self.cfg.onset_delay, dur)
        return '<tptz:GotoPresetResponse xmlns:tptz="%s"/>' % p.PTZ

    def op_AbsoluteMove(self, el, now):
        """Handle AbsoluteMove by easing pan/tilt and/or zoom to a position.

        Args:
            el: request body element holding Position/PanTilt and/or Position/Zoom.
            now: float current time in seconds.

        Returns:
            str AbsoluteMoveResponse XML.

        Raises:
            SimFault: InvalidArgVal if no position is given, zoom is requested on a camera without zoom, or
                the zoom is outside [0, 1].

        Side effects: records the command and starts ease moves; pan/tilt targets are Position divided by
            cfg.pos_k, clamped to +-5, and the tilt target is kept when cfg.tilt_position_dead.
        """
        c = self.cfg
        self._note_cmd(now, 'AbsoluteMove')
        pt = self._vec(el, f'{{{p.PTZ}}}Position/{{{p.TT}}}PanTilt')
        zm = el.find(f'{{{p.PTZ}}}Position/{{{p.TT}}}Zoom')
        if pt is None and zm is None:
            raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'no position')
        dur = 1.0
        if pt is not None:
            tp = max(-5.0, min(5.0, pt[0] / c.pos_k[0]))
            tt = self.tilt.final(now) if c.tilt_position_dead else max(-5.0, min(5.0, pt[1] / c.pos_k[1]))
            dur += 1.5 * (abs(tp - self.pan.final(now)) + abs(tt - self.tilt.final(now)))
            self.pan.move_to(now, tp, c.onset_delay, dur)
            self.tilt.move_to(now, tt, c.onset_delay, dur)
        if zm is not None:
            if not c.zoom:
                raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'no zoom')
            z = float(zm.get('x'))
            if not 0.0 <= z <= 1.0:
                raise SimFault('Sender', ['ter:InvalidArgs', 'ter:InvalidArgVal'], 'zoom out of range')
            self.zoom.move_to(now, z, c.onset_delay, 1.0 + abs(z - self.zoom.final(now)))
        return '<tptz:AbsoluteMoveResponse xmlns:tptz="%s"/>' % p.PTZ


class _Handler(BaseHTTPRequestHandler):
    """HTTP request handler serving SOAP POSTs and the JPEG snapshot for a SimServer.
    """
    def log_message(self, *args):
        """Silence the default per-request logging.

        Args:
            *args: ignored.

        Returns:
            None.
        """
        pass

    def do_POST(self):
        """Answer a SOAP POST through the camera.

        Returns:
            None.

        Side effects: reads the request body, calls the sim's handle() and writes the status, headers and
            reply to the socket.
        """
        data = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        code, reply = self.server.sim.handle(data)
        self.send_response(code)
        self.send_header('Content-Type', 'application/soap+xml')
        self.send_header('Content-Length', str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_GET(self):
        """Serve /snapshot.jpg as a JPEG and answer 404 for any other path.

        Returns:
            None.

        Side effects: renders a frame for the snapshot and writes the response to the socket.
        """
        if self.path.startswith('/snapshot.jpg'):
            body = self.server.sim.jpeg()
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class SimServer:
    """Run a SimCamera behind a local HTTP server on 127.0.0.1.

    Attributes:
        sim: the SimCamera served.
        httpd: the ThreadingHTTPServer.
        thread: serving thread (None until start()).
        port: int bound port.
        onvif_url, snapshot_url: str endpoint URLs.

    Args:
        sim: SimCamera to serve.
        port: int TCP port, 0 for a free one (default 0).
    """
    def __init__(self, sim, port=0):
        """Bind the server socket and publish the endpoint URLs.

        Args:
            sim: SimCamera to serve.
            port: int TCP port, 0 for a free one (default 0).

        Returns:
            None.

        Side effects: binds a listening socket and sets sim.snapshot_url.
        """
        self.sim = sim
        self.httpd = ThreadingHTTPServer(('127.0.0.1', port), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.sim = sim
        self.thread = None
        self.port = self.httpd.server_address[1]
        self.onvif_url = 'http://127.0.0.1:%d/onvif/service' % self.port
        self.snapshot_url = 'http://127.0.0.1:%d/snapshot.jpg' % self.port
        sim.snapshot_url = self.snapshot_url

    def start(self):
        """Start serving requests on a daemon thread.

        Returns:
            self, to allow chaining.

        Side effects: starts a background thread.
        """
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        """Stop serving and release the socket.

        Returns:
            None.

        Side effects: shuts down the HTTP server and closes its socket.
        """
        self.httpd.shutdown()
        self.httpd.server_close()


def main():
    """Run the simulator stand-alone with the real clock until interrupted.

    Command-line options: --port (default 8080), --tilt-inverted, --zoom, --no-relative, --min-step.

    Returns:
        None.

    Side effects: starts an HTTP server, prints the ONVIF and snapshot URLs and credentials, blocks until
        Ctrl-C, then stops the server.
    """
    ap = argparse.ArgumentParser(description='Simulated ONVIF PTZ camera (real clock).')
    ap.add_argument('--port', type=int, default=8080)
    ap.add_argument('--tilt-inverted', action='store_true')
    ap.add_argument('--zoom', action='store_true')
    ap.add_argument('--no-relative', action='store_true')
    ap.add_argument('--min-step', type=float, default=0.0)
    args = ap.parse_args()
    sim = SimCamera(SimConfig(tilt_inverted=args.tilt_inverted, zoom=args.zoom, relative_move=not args.no_relative, min_step=args.min_step))
    srv = SimServer(sim, args.port).start()
    print('ONVIF: %s  snapshot: %s  user=%s password=%s' % (srv.onvif_url, srv.snapshot_url, sim.cfg.user, sim.cfg.password))
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.stop()


if __name__ == '__main__':
    main()
