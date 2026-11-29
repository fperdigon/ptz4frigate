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
    """Large textured scene: colour blobs, many shapes and some text. ORB-friendly."""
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
    """Shared (positive, negative) uint8 noise frames: drawing them per camera costs seconds."""
    key = (width, height, sigma)
    if key not in _NOISE:
        n = np.rint(np.random.RandomState(4242).randn(frames, height, width) * sigma)
        pos = np.clip(n, 0, 255).astype(np.uint8)
        neg = np.clip(-n, 0, 255).astype(np.uint8)
        _NOISE[key] = ([cv2.merge([f, f, f]) for f in pos], [cv2.merge([f, f, f]) for f in neg])
    return _NOISE[key]


class Axis:
    """One scalar axis with smooth-step moves or an open-ended continuous run."""

    def __init__(self, p0=0.0):
        self.mode, self.p0, self.target = 'ease', p0, p0
        self.t0 = self.t1 = 0.0
        self.rate = 0.0
        self.stop_t = None   # continuous: when Stop / Timeout arrived
        self.coast = 0.0     # continuous: keeps moving this long after stop_t (stop dynamics)

    def pos(self, t):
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
        return float('inf') if self.stop_t is None else self.stop_t + self.coast

    def final(self, t):
        return self.target if self.mode == 'ease' else self.pos(t)

    def moving(self, t):
        if self.mode == 'ease':
            return self.t0 < t < self.t1
        return t < self.end()

    def move_to(self, now, target, onset, dur):
        self.p0 = self.pos(now)
        self.mode, self.target = 'ease', target
        self.t0 = now + onset
        self.t1 = self.t0 + max(dur, 1e-6)

    def start_cont(self, now, rate, latency, timeout=None, coast=0.0):
        """Open-ended run; `timeout` (camera-side, from receipt) schedules the stop by itself."""
        self.coast = coast
        if self.mode == 'cont' and self.rate == rate and self.moving(now):
            self.stop_t = None if timeout is None else now + timeout   # another axis' update: motor not restarted
            return
        self.p0 = self.pos(now)
        self.mode, self.rate = 'cont', rate
        self.stop_t = None if timeout is None else now + timeout
        self.t0 = now + latency

    def stop(self, now, coast=0.0):
        if self.mode == 'cont' and self.moving(now) and (self.stop_t is None or now < self.stop_t) and coast > 0:
            self.stop_t, self.coast = now, coast   # decelerates (keeps its rate) for `coast` seconds
            return
        cur = self.pos(now)
        self.mode, self.p0, self.target = 'ease', cur, cur
        self.t0 = self.t1 = now


def curve_value(table, g):
    """Piecewise-linear |generic| -> shift; linear extrapolation past the last point."""
    g = abs(g)
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if g <= x1:
            return y0 + (g - x0) / (x1 - x0) * (y1 - y0)
    (x0, y0), (x1, y1) = table[-2], table[-1]
    return y1 + (g - x1) * (y1 - y0) / (x1 - x0)


def verify_wsse(root, user, password):
    """Independent WS-Security UsernameToken PasswordDigest check (SHA-1 of nonce + created + password)."""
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
    def __init__(self, code, subcodes, reason, http=400):
        Exception.__init__(self, reason)
        self.code, self.subcodes, self.reason, self.http = code, subcodes, reason, http


def c500_profile(**overrides):
    """Regression profile of the real Tapo C500 (examples/tapo-c500-NOTES.md): tilt inverted with a noisy
    plateau of about 0.016 FOV for generic steps up to 0.05, upward moves weaker than downward ones, and pan
    moves that drag the picture vertically a little."""
    cfg = dict(tilt_inverted=True,
               tilt_curve=[(0.0, 0.0), (0.015, 0.0081), (0.02, 0.0082), (0.05, 0.0083), (0.1, 0.0427), (0.2, 0.1436), (0.3, 0.2509)],
               tilt_noise=(0.04, 0.004), tilt_asym=(1.0, 0.85), pan_to_tilt_coupling=0.03, settle_base=1.8, settle_per_unit=3.0)
    cfg.update(overrides)
    return SimConfig(**cfg)


class SimCamera:
    def __init__(self, cfg=None, clock=None):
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
        t = self.clock.now() if t is None else t
        return 1.0 + self.zoom.pos(t) * (self.cfg.zoom_max - 1.0)

    def true_shift(self, axis, generic, mag=1.0):
        """Noise-free image shift of the image centre as a fraction of the frame, signed in the content direction
        Frigate expects (+ = camera right/up)."""
        c = self.cfg
        table, asym, inv = (c.pan_curve, c.pan_asym, c.pan_inverted) if axis == 'pan' else (c.tilt_curve, c.tilt_asym, c.tilt_inverted)
        if generic == 0:
            return 0.0
        mag_shift = curve_value(table, generic) * asym[0 if generic > 0 else 1] * mag
        return math.copysign(mag_shift, generic) * (-1 if inv else 1)

    def true_fov(self, axis, generic, mag=1.0):
        return 2.0 * self.true_shift(axis, generic, mag)

    def _noisy_shift(self, axis, generic):
        c = self.cfg
        rel, ab = c.pan_noise if axis == 'pan' else c.tilt_noise
        s = self.true_shift(axis, generic)   # axis state is angular (wide-frame units); zoom scales the image at render time
        return s * (1 + rel * self.rng.randn()) + ab * self.rng.randn()

    def settle_duration(self, gp, gt):
        return self.cfg.settle_base + self.cfg.settle_per_unit * max(abs(gp), abs(gt))

    def state(self, t=None):
        t = self.clock.now() if t is None else t
        return self.pan.pos(t), self.tilt.pos(t), self.zoom.pos(t)

    def render(self):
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
        c = self.cfg
        if c.frame_noise:
            with self.lock:
                bank = noise_bank(c.width, c.height, c.frame_noise)
                i = self.frame_rng.randint(0, len(bank[0]))
            frame = cv2.subtract(cv2.add(frame, bank[0][i]), bank[1][i])
        return frame

    def jpeg(self):
        ok, buf = cv2.imencode('.jpg', self.render(), [cv2.IMWRITE_JPEG_QUALITY, 92])
        return buf.tobytes()

    # ----- SOAP -----
    def verify(self, root):
        return verify_wsse(root, self.cfg.user, self.cfg.password)

    def handle(self, data):
        """Returns (http_status, xml_bytes)."""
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
        return ('<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="%s"><s:Body>%s</s:Body></s:Envelope>' % (SOAP12, inner)).encode()

    def _fault(self, f):
        sub = ''
        for code in reversed(f.subcodes):
            sub = '<s:Subcode><s:Value>%s</s:Value>%s</s:Subcode>' % (code, sub)
        return self._envelope('<s:Fault><s:Code><s:Value>s:%s</s:Value>%s</s:Code><s:Reason><s:Text xml:lang="en">%s</s:Text></s:Reason></s:Fault>' % (f.code, sub, f.reason)).replace(
            b'<s:Envelope ', ('<s:Envelope xmlns:ter="%s" ' % ERR).encode(), 1)

    def dead_reckoned(self, now):
        out = []
        for i, axis in enumerate(('pan', 'tilt')):
            total = self.dr[i]
            if axis in self.dr_runs:
                start, velocity, end = self.dr_runs[axis]
                total += velocity * self.cfg.dr_gain[i] * max(0.0, min(now, end if end is not None else now) - start)
            out.append(total)
        return tuple(out)

    def _settle_runs(self, now):
        for i, axis in enumerate(('pan', 'tilt')):
            if axis in self.dr_runs:
                start, velocity, end = self.dr_runs.pop(axis)
                self.dr[i] += velocity * self.cfg.dr_gain[i] * max(0.0, min(now, end if end is not None else now) - start)

    def _vec(self, el, path):
        v = el.find(path)
        if v is None:
            return None
        return float(v.get('x', 0)), float(v.get('y', 0))

    # ops
    def op_GetStatus(self, el, now):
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
        presets = ''.join('<tptz:Preset token="%s"><tt:Name>preset%s</tt:Name></tptz:Preset>' % (t, t) for t in self.cfg.presets)
        return '<tptz:GetPresetsResponse xmlns:tptz="%s" xmlns:tt="%s">%s</tptz:GetPresetsResponse>' % (p.PTZ, p.TT, presets)

    def op_GetNodes(self, el, now):
        c = self.cfg
        rel = ('<tt:RelativePanTiltTranslationSpace><tt:URI>%s</tt:URI></tt:RelativePanTiltTranslationSpace>' % p.GENERIC) if c.relative_move else ''
        z = ('<tt:AbsoluteZoomPositionSpace><tt:URI>http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace</tt:URI></tt:AbsoluteZoomPositionSpace>') if c.zoom else ''
        return ('<tptz:GetNodesResponse xmlns:tptz="%s" xmlns:tt="%s"><tptz:PTZNode token="node1"><tt:Name>node</tt:Name><tt:SupportedPTZSpaces>'
                '<tt:AbsolutePanTiltPositionSpace><tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace</tt:URI></tt:AbsolutePanTiltPositionSpace>%s'
                '<tt:ContinuousPanTiltVelocitySpace><tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace</tt:URI></tt:ContinuousPanTiltVelocitySpace>%s'
                '</tt:SupportedPTZSpaces></tptz:PTZNode></tptz:GetNodesResponse>') % (p.PTZ, p.TT, z, rel)

    def op_GetProfiles(self, el, now):
        return '<trt:GetProfilesResponse xmlns:trt="%s"><trt:Profiles token="profile_1" fixed="true"/></trt:GetProfilesResponse>' % MEDIA

    def op_GetSnapshotUri(self, el, now):
        return ('<trt:GetSnapshotUriResponse xmlns:trt="%s" xmlns:tt="%s"><trt:MediaUri><tt:Uri>%s</tt:Uri></trt:MediaUri></trt:GetSnapshotUriResponse>'
                % (MEDIA, p.TT, self.snapshot_url))

    def _note_cmd(self, now, op):
        self.commands.append((now, op))

    def op_RelativeMove(self, el, now):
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
        self._note_cmd(now, 'Stop')
        self._settle_runs(now)
        self.pan.stop(now, self.cfg.cont_stop_coast)
        self.tilt.stop(now, self.cfg.cont_stop_coast)
        return '<tptz:StopResponse xmlns:tptz="%s"/>' % p.PTZ

    def op_GotoPreset(self, el, now):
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
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        code, reply = self.server.sim.handle(data)
        self.send_response(code)
        self.send_header('Content-Type', 'application/soap+xml')
        self.send_header('Content-Length', str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_GET(self):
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
    def __init__(self, sim, port=0):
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
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def main():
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
