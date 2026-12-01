#!/usr/bin/env python3
"""Auto-calibration for ptz4frigate.

Moves an ONVIF PTZ camera in small, capped steps, measures how far the picture
really moved (ORB features + RANSAC homography, phase correlation only as a
cross-check) and writes the per-axis tables the proxy needs.

Safety: one GetStatus first (abort on any auth fault, never retry auth), hard
cap |generic| <= --max-step, >= --min-interval seconds between motion commands,
always return to the start view in `finally`. Only these ONVIF calls are ever
sent: GetStatus, GetPresets, GetNodes, GetProfiles, GetSnapshotUri,
RelativeMove, ContinuousMove, Stop, GotoPreset, AbsoluteMove.

Frigate FOV convention (autotrack.py): pan = (cx/w - 0.5)*2, tilt = (0.5 - cy/h)*2,
i.e. FOV 1.0 = half a frame; +pan = camera turns right (content moves left);
+tilt = camera turns up (content moves down).
"""
import schema
import motion
import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

import cv2
import numpy as np

import proxy as p

MEDIA = 'http://www.onvif.org/ver10/media/wsdl'
VELOCITY_GENERIC = 'http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace'
AXES = ('pan', 'tilt')
cv2.setNumThreads(2)   # shared workstation: do not spin every core for 640x360 frames
MAX_FRAME_W = 960


# --------------------------------------------------------------------------- errors / clocks
class CalibrationError(Exception):
    """Base error for any calibration failure (measurement, transport or setup problem)."""
    pass


class SafetyError(CalibrationError):
    """Raised when a command would break a hard safety limit (disallowed operation, step above --max-step, bad timeout, empty target)."""
    pass


class AuthAbort(CalibrationError):
    """Raised when camera or snapshot authentication was rejected; the run must stop and never retry auth."""
    pass


class OnvifFault(CalibrationError):
    """ONVIF SOAP fault returned by the camera.

    Attributes:
        status: HTTP status code of the response (int).
        code: top-level fault code string, '' if none.
        subcodes: list of nested fault code strings (list of str).
        reason: human-readable fault reason text (str).
    """
    def __init__(self, status, code, subcodes, reason):
        """Build the fault and its combined error message.

        Args:
            status: HTTP status code of the response (int).
            code: top-level fault code (str).
            subcodes: nested fault codes in order (list of str).
            reason: fault reason text (str).

        Returns:
            None.
        """
        CalibrationError.__init__(self, '%s %s %s' % (code, '/'.join(subcodes), reason))
        self.status, self.code, self.subcodes, self.reason = status, code, subcodes, reason

    def short(self):
        """Return the most specific fault code without its namespace prefix.

        Returns:
            str: last subcode (else the top code, else 'fault') with any 'prefix:' removed.
        """
        return (self.subcodes[-1] if self.subcodes else self.code or 'fault').split(':')[-1]

    def is_unsupported(self):
        """Tell whether the fault means the camera does not support the requested operation.

        Returns:
            bool: True if the code, subcodes or reason contain a known "not supported/implemented" marker (case-insensitive).
        """
        s = (self.code + ' ' + ' '.join(self.subcodes) + ' ' + self.reason).lower()
        return any(k in s for k in ('actionnotsupported', 'notsupported', 'notimplemented', 'optionaltimenotsupported'))


from clocks import RealClock, VirtualClock  # noqa: E402,F401


# --------------------------------------------------------------------------- frame sources
class FrameSource:
    """Base class for a source of camera frames.

    Attributes:
        capture_time: optional time the last grabbed frame was captured, in the calibrator clock's time base (float seconds).
            A source that knows it sets it; otherwise the request midpoint is used. None by default.
    """
    # Optional: a source that knows when its last frame was captured (in the calibrator clock's
    # time base) sets `capture_time`; otherwise the request midpoint is used.
    capture_time = None
    def grab(self):
        """Capture one frame.

        Returns:
            numpy.ndarray: BGR image.

        Raises:
            NotImplementedError: always, in the base class; subclasses must override.
        """
        raise NotImplementedError

    def close(self):
        """Release any resources held by the source (no-op in the base class).

        Returns:
            None.
        """
        pass


def _decode(data):
    """Decode encoded image bytes into a BGR image.

    Args:
        data: encoded image bytes, e.g. JPEG (bytes).

    Returns:
        numpy.ndarray: decoded BGR image.

    Raises:
        CalibrationError: if the bytes are not a decodable image.
    """
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise CalibrationError('Snapshot is not a decodable image')
    return img


class HttpSnapshotSource(FrameSource):
    """Frame source reading an HTTP JPEG snapshot (Frigate latest.jpg, go2rtc frame.jpeg, camera snapshot URI).

    Digest and basic auth are supported; system proxies are bypassed. After a 401/403 the source (or its `client`
    attribute, when set) is marked blocked and never contacts the server again.

    Args:
        url: snapshot URL (str).
        user: optional username for digest/basic auth (str or None).
        password: password for `user`; None is treated as empty (str or None).
        timeout: per-request timeout in seconds (float).
    """

    def __init__(self, url, user=None, password=None, timeout=10):
        """Create the source and its URL opener.

        Args:
            url: snapshot URL (str).
            user: optional username for digest/basic auth (str or None).
            password: password for `user`; None is treated as empty (str or None).
            timeout: per-request timeout in seconds (float).

        Returns:
            None.
        """
        self.url, self.timeout = url, timeout
        handlers = [urllib.request.ProxyHandler({})]
        if user:
            mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            mgr.add_password(None, url, user, password or '')
            handlers += [urllib.request.HTTPDigestAuthHandler(mgr), urllib.request.HTTPBasicAuthHandler(mgr)]
        self.opener = urllib.request.build_opener(*handlers)

    def resolve_url(self):
        """Return the URL to request.

        Returns:
            str: the configured snapshot URL.
        """
        return self.url

    def grab(self):
        """Download and decode one snapshot.

        Returns:
            numpy.ndarray: decoded BGR image (response body read up to 20 MB).

        Raises:
            AuthAbort: if the server answers 401/403, or auth was rejected earlier (no further requests are sent).
            CalibrationError: on any other HTTP error or an undecodable image.

        Side effects: one HTTP request; sets the `blocked` flag on the owning client (or on self) after an auth rejection.
        """
        state = getattr(self, 'client', self)
        if getattr(state, 'blocked', False):
            raise AuthAbort('Snapshot authentication previously rejected')
        req = urllib.request.Request(self.resolve_url(), headers={'Cache-Control': 'no-cache'})
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                if r.code in (401, 403):
                    raise urllib.error.HTTPError(req.full_url, r.code, 'Rejected', r.headers, None)
                return _decode(r.read(20_000_000))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                state.blocked = True
                raise AuthAbort('Snapshot credentials rejected; no further requests') from None
            raise CalibrationError('Snapshot HTTP failure: %s' % exc.code) from None


class OnvifSnapshotSource(HttpSnapshotSource):
    """HTTP snapshot source whose URL is obtained once through ONVIF GetSnapshotUri.

    Attributes:
        client: OnvifClient used to look up the snapshot URI and supplying the credentials.
    """

    def __init__(self, client, user, password):
        """Create the source; the URL is resolved lazily on first use.

        Args:
            client: OnvifClient used for GetSnapshotUri and credentials.
            user: username for snapshot auth (str).
            password: password for snapshot auth (str).

        Returns:
            None.
        """
        HttpSnapshotSource.__init__(self, '', user, password)
        self.client, self._resolved = client, None

    def resolve_url(self):
        """Return the snapshot URI, asking the camera on the first call only.

        Returns:
            str: snapshot URI from GetSnapshotUri (cached afterwards).

        Raises:
            CalibrationError: if the camera returns no snapshot URI (via the client).

        Side effects: first call sends GetSnapshotUri and replaces the URL opener with one using the client's digest/basic credentials.
        """
        if self._resolved is None:
            uri = self.client.get_snapshot_uri()
            self._resolved = uri
            mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            mgr.add_password(None, uri, self.client.user, self.client.password)
            self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPDigestAuthHandler(mgr),
                                                      urllib.request.HTTPBasicAuthHandler(mgr))
        return self._resolved


class RtspSource(FrameSource):
    """Frame source reading an RTSP stream through OpenCV.

    Attributes:
        cap: the cv2.VideoCapture.
        flush: number of buffered frames discarded before each read (int).
    """
    def __init__(self, url, flush=5):
        """Open the RTSP stream.

        Args:
            url: RTSP URL (str).
            flush: frames to drop before each read so the frame is recent (int).

        Returns:
            None.

        Raises:
            CalibrationError: if the stream cannot be opened.

        Side effects: opens a network video capture.
        """
        self.cap, self.flush = cv2.VideoCapture(url), flush
        if not self.cap.isOpened():
            raise CalibrationError('Cannot open RTSP stream')

    def grab(self):
        """Read the most recent frame, skipping buffered ones.

        Returns:
            numpy.ndarray: BGR image.

        Raises:
            CalibrationError: if the read fails.
        """
        for _ in range(self.flush):
            self.cap.grab()
        ok, img = self.cap.read()
        if not ok:
            raise CalibrationError('RTSP read failed')
        return img

    def close(self):
        """Release the video capture.

        Returns:
            None.

        Side effects: closes the stream.
        """
        self.cap.release()


class CallableSource(FrameSource):
    """Frame source wrapping any zero-argument callable that returns a BGR ndarray (used by the simulator tests).

    Attributes:
        fn: callable returning a BGR image.
        stamp: optional zero-argument callable returning the capture time of the frame just produced.
    """

    def __init__(self, fn, stamp=None):
        """Store the frame callable and optional capture-time callable.

        Args:
            fn: zero-argument callable returning a BGR ndarray.
            stamp: optional zero-argument callable returning the capture time (float seconds); None to use the request midpoint.

        Returns:
            None.
        """
        self.fn, self.stamp = fn, stamp

    def grab(self):
        """Call the wrapped callable for one frame.

        Returns:
            numpy.ndarray: the image returned by `fn`.

        Side effects: sets `capture_time` from `stamp()` when a stamp callable was given.
        """
        img = self.fn()
        if self.stamp is not None:
            self.capture_time = self.stamp()
        return img


def normalise(img):
    """Downscale a frame so its width does not exceed MAX_FRAME_W.

    Args:
        img: image (numpy.ndarray, height x width [x channels]).

    Returns:
        numpy.ndarray: the same image if already narrow enough, else a copy resized to MAX_FRAME_W wide keeping the aspect ratio.
    """
    h, w = img.shape[:2]
    if w > MAX_FRAME_W:
        img = cv2.resize(img, (MAX_FRAME_W, int(round(h * MAX_FRAME_W / w))), interpolation=cv2.INTER_AREA)
    return img


# --------------------------------------------------------------------------- image measurement
_ORB = None


def _gray(img):
    """Convert an image to single-channel grayscale.

    Args:
        img: BGR (3-dimensional) or already gray image (numpy.ndarray).

    Returns:
        numpy.ndarray: grayscale image (the input unchanged if it is not 3-dimensional).
    """
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img


def small_gray(img):
    """Produce a tiny blurred grayscale thumbnail for cheap frame-difference checks.

    Args:
        img: BGR or gray image (numpy.ndarray).

    Returns:
        numpy.ndarray: float32 gray image 160 pixels wide (aspect kept), Gaussian-blurred with a 5x5 kernel.
    """
    g = _gray(img)
    s = cv2.resize(g, (160, max(1, int(round(g.shape[0] * 160.0 / g.shape[1])))), interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(s.astype(np.float32), (5, 5), 0)


def frame_motion(a_small, b_small):
    """Measure how much two thumbnails differ.

    Args:
        a_small: first thumbnail from small_gray (numpy.ndarray).
        b_small: second thumbnail of the same size (numpy.ndarray).

    Returns:
        float: mean absolute pixel difference (gray levels).
    """
    return float(np.mean(np.abs(a_small - b_small)))


def count_keypoints(img):
    """Count ORB keypoints in an image to judge whether the scene is textured enough to track.

    Args:
        img: BGR or gray image (numpy.ndarray).

    Returns:
        int: number of detected ORB keypoints (at most 2000).

    Side effects: lazily creates the module-level ORB detector `_ORB`.
    """
    global _ORB
    if _ORB is None:
        _ORB = cv2.ORB_create(nfeatures=2000, fastThreshold=10)
    return len(_ORB.detect(_gray(img), None))


@dataclass
class Shift:
    """Measured displacement of the image centre between two frames.

    Attributes:
        dx: horizontal content displacement of the image centre in pixels (+ = content moved right).
        dy: vertical content displacement in pixels (+ = content moved down).
        inliers: number of RANSAC inlier matches (int).
        matches: number of matches that passed the ratio test (int).
        w: frame width in pixels (int).
        h: frame height in pixels (int).
    """
    dx: float          # content displacement of the image centre, pixels (+ = content moved right)
    dy: float          # (+ = content moved down)
    inliers: int
    matches: int
    w: int
    h: int

    @property
    def fx(self):
        """Return the horizontal shift as a fraction of the frame width.

        Returns:
            float: dx / w.
        """
        return self.dx / self.w

    @property
    def fy(self):
        """Return the vertical shift as a fraction of the frame height.

        Returns:
            float: dy / h.
        """
        return self.dy / self.h

    def fov(self):
        """Convert the shift to Frigate FOV units.

        Returns:
            tuple (pan, tilt) of floats in FOV units (1.0 = half a frame); +pan = content moved left, +tilt = content moved down.
        """
        return -2.0 * self.fx, 2.0 * self.fy


def estimate_shift(a, b, min_inliers=12):
    """Estimate the displacement of the image centre between two frames.

    Uses ORB features, a ratio test and a RANSAC homography (falling back to a partial affine transform when the
    homography is unreliable). Robust to the perspective change of tilting, unlike phase correlation.

    Args:
        a: reference frame (BGR or gray numpy.ndarray).
        b: later frame of the same size (numpy.ndarray).
        min_inliers: minimum keypoints, good matches and RANSAC inliers required (int).

    Returns:
        Shift with the centre displacement in pixels, or None if no reliable match was found.

    Side effects: lazily creates the module-level ORB detector `_ORB`.
    """
    global _ORB
    if _ORB is None:
        _ORB = cv2.ORB_create(nfeatures=2000, fastThreshold=10)
    ga, gb = _gray(a), _gray(b)
    ka, da = _ORB.detectAndCompute(ga, None)
    kb, db = _ORB.detectAndCompute(gb, None)
    if da is None or db is None or len(ka) < min_inliers or len(kb) < min_inliers:
        return None
    knn = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
    good = [m[0] for m in knn if len(m) == 2 and m[0].distance < 0.8 * m[1].distance]
    if len(good) < min_inliers:
        return None
    pa = np.float32([ka[m.queryIdx].pt for m in good])
    pb = np.float32([kb[m.trainIdx].pt for m in good])
    h, w = ga.shape[:2]
    cen = np.array([w / 2.0, h / 2.0, 1.0])
    H, mask = cv2.findHomography(pa, pb, cv2.RANSAC, 3.0)
    n = int(mask.sum()) if mask is not None else 0
    ok = H is not None and n >= min_inliers and n >= 0.25 * len(good) and abs(H[2, 2]) > 1e-9
    if ok:
        H = H / H[2, 2]
        v = H @ cen
        if abs(v[2]) < 1e-6 or abs(H[2, 0]) * w > 0.5 or abs(H[2, 1]) * h > 0.5:
            ok = False
    if not ok:
        M, mask = cv2.estimateAffinePartial2D(pa, pb, method=cv2.RANSAC, ransacReprojThreshold=3.0)
        n = int(mask.sum()) if mask is not None else 0
        if M is None or n < min_inliers or n < 0.25 * len(good):
            return None
        c2 = M @ cen
        return Shift(float(c2[0] - cen[0]), float(c2[1] - cen[1]), n, len(good), w, h)
    c2 = v[:2] / v[2]
    return Shift(float(c2[0] - cen[0]), float(c2[1] - cen[1]), n, len(good), w, h)


def phase_shift(a, b):
    """Estimate the content shift by phase correlation (cross-check only, never used for tables).

    Args:
        a: reference frame (BGR or gray numpy.ndarray).
        b: later frame of the same size (numpy.ndarray).

    Returns:
        tuple (dx, dy) of floats: content shift in pixels.

    Raises:
        cv2.error: propagated from OpenCV if the correlation cannot be computed.
    """
    ga, gb = np.float32(_gray(a)), np.float32(_gray(b))
    win = cv2.createHanningWindow((ga.shape[1], ga.shape[0]), cv2.CV_32F)
    (dx, dy), _ = cv2.phaseCorrelate(ga, gb, win)
    return dx, dy


# --------------------------------------------------------------------------- ONVIF client
@dataclass
class Status:
    """Parsed ONVIF PTZ status.

    Attributes:
        pan: reported pan Position, or None if absent (float or None).
        tilt: reported tilt Position (float or None).
        zoom: reported zoom Position (float or None).
        move_pan_tilt: MoveStatus text for pan/tilt, e.g. IDLE or MOVING (str or None).
    """
    pan: Optional[float] = None
    tilt: Optional[float] = None
    zoom: Optional[float] = None
    move_pan_tilt: Optional[str] = None


@dataclass
class NodeInfo:
    """PTZ node capabilities relevant to calibration.

    Attributes:
        relative_spaces: URIs of supported relative pan/tilt translation spaces (list of str).
        continuous_pan_tilt: True if a continuous pan/tilt velocity space exists.
        absolute_zoom: True if an absolute zoom position space exists.
        absolute_pan_tilt: True if an absolute pan/tilt position space exists.
    """
    relative_spaces: List[str] = field(default_factory=list)
    continuous_pan_tilt: bool = False
    absolute_zoom: bool = False
    absolute_pan_tilt: bool = False


class OnvifClient:
    """Digest-auth SOAP client for ONVIF PTZ and media calls with the safety rules baked in.

    Only operations in ALLOWED are ever sent, motion commands are rate limited and capped, and after an auth
    failure nothing more is sent.

    Attributes:
        url: PTZ service URL (str).
        media_url: media service URL (str).
        user, password: credentials (str).
        profile: media profile token (str).
        clock: clock providing now()/sleep().
        max_step: hard cap on |generic| speed or translation (float).
        min_interval: minimum seconds between motion commands (float).
        timeout: HTTP timeout in seconds (float).
        blocked: True once authentication was rejected.
        last_cmd: send time of the last throttled motion command.
        last_stop: send time of the last Stop (None if none sent).
        sent: operation names sent so far, in order (list of str).
    """
    PTZ_COMMANDS = ('RelativeMove', 'ContinuousMove', 'GotoPreset', 'AbsoluteMove')
    ALLOWED = {'GetStatus', 'GetPresets', 'GetNodes', 'GetProfiles', 'GetSnapshotUri', 'RelativeMove', 'ContinuousMove',
               'Stop', 'GotoPreset', 'AbsoluteMove'}

    def __init__(self, url, user, password, profile='profile_1', clock=None, max_step=0.3, min_interval=2.5,
                 media_url=None, timeout=10, log=None):
        """Create the client.

        Args:
            url: PTZ service URL (str).
            user: camera username (str).
            password: camera password (str).
            profile: media profile token (str).
            clock: object with now() and sleep(); a RealClock when None.
            max_step: hard cap on |generic| values for motion commands (float).
            min_interval: minimum seconds between motion commands (float).
            media_url: media service URL; defaults to `url` when None (str or None).
            timeout: HTTP timeout in seconds (float).
            log: accepted for call compatibility; not used by the client.

        Returns:
            None.
        """
        self.url, self.media_url = url, media_url or url
        self.user, self.password, self.profile = user, password, profile
        self.clock = clock or RealClock()
        self.max_step, self.min_interval, self.timeout = max_step, min_interval, timeout
        self.blocked = False
        self.last_cmd = -1e9      # send time of the last throttled motion command
        self.last_stop = None     # send time of the last Stop
        self.sent = []            # operation names in order
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), p.NoRedirect())

    # ----- transport
    def _call(self, op, inner='', ns=p.PTZ, url=None):
        """Send one allowed ONVIF operation and return the parsed response.

        Args:
            op: operation name; must be in ALLOWED (str).
            inner: XML fragment placed inside the request element (str).
            ns: XML namespace of the operation (str); PTZ namespace by default.
            url: service URL override; the PTZ URL when None (str or None).

        Returns:
            xml.etree.ElementTree.Element: root of the parsed SOAP response.

        Raises:
            SafetyError: if `op` is not in ALLOWED.
            AuthAbort: if auth already failed, or the camera rejects auth now (HTTP 401/403 style failure).
            CalibrationError: on network errors or an unparseable response.
            OnvifFault: if the response holds a SOAP Fault or an HTTP status of 400 or more.

        Side effects: sleeps to honour min_interval before motion commands, sends an HTTP request, updates last_cmd,
        last_stop, sent and (on auth failure) blocked.
        """
        if op not in self.ALLOWED:
            raise SafetyError('Operation not allowed: ' + op)
        if self.blocked:
            raise AuthAbort('Authentication failed earlier; refusing to send anything else')
        if op in self.PTZ_COMMANDS:
            wait = self.last_cmd + self.min_interval - self.clock.now()
            if wait > 0:
                self.clock.sleep(wait)
        root = p.soap(ET.fromstring('<x:%s xmlns:x="%s" xmlns:tt="%s">%s</x:%s>' % (op, ns, p.TT, inner, op)))
        p.sign(root, self.user, self.password)
        req = urllib.request.Request(url or self.url, data=p.serialize(root), headers={'Content-Type': 'application/soap+xml; charset=utf-8'})
        sent_at = self.clock.now()
        if op in self.PTZ_COMMANDS:
            self.last_cmd = sent_at
        elif op == 'Stop':
            self.last_stop = sent_at
            self.last_cmd = max(self.last_cmd, sent_at)
        self.sent.append(op)
        try:
            try:
                resp = self.opener.open(req, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                resp = exc
            with resp:
                code, data = resp.code, resp.read(2_000_001)
        except (urllib.error.URLError, OSError) as exc:
            raise CalibrationError('Network error during %s: %s' % (op, exc))
        if p.auth_failure(code, data):
            self.blocked = True
            raise AuthAbort('Authentication rejected during %s (HTTP %s); stopping, never retrying auth' % (op, code))
        try:
            result = p.parse(data)
        except (ValueError, ET.ParseError):
            raise CalibrationError('Unparseable response to %s (HTTP %s)' % (op, code))
        fault = next((e for e in result.iter() if p.local(e.tag) == 'Fault'), None)
        if fault is not None or code >= 400:
            raise self._fault(code, fault)
        return result

    @staticmethod
    def _fault(code, fault):
        """Convert a SOAP Fault element into an OnvifFault.

        Args:
            code: HTTP status code (int).
            fault: the Fault element, or None when only the HTTP status indicated failure.

        Returns:
            OnvifFault carrying the first fault code as the top code, the rest as subcodes and the reason text.
        """
        codes, reason = [], ''
        top = ''
        if fault is not None:
            for e in fault.iter():
                name = p.local(e.tag)
                if name == 'Value' and e.text:
                    codes.append(e.text.strip())
                elif name in ('Text', 'faultstring') and e.text:
                    reason = e.text.strip()
                elif name == 'faultcode' and e.text:
                    codes.append(e.text.strip())
            top = codes[0] if codes else ''
        return OnvifFault(code, top, codes[1:], reason)

    def _cap(self, *values):
        """Check that motion values respect the --max-step cap.

        Args:
            *values: generic pan/tilt values to check (float).

        Returns:
            None.

        Raises:
            SafetyError: if any value is non-finite or its magnitude exceeds max_step.
        """
        for v in values:
            if not math.isfinite(v) or abs(v) > self.max_step + 1e-9:
                raise SafetyError('|%s| exceeds --max-step %s' % (v, self.max_step))

    def _tok(self):
        """Build the ProfileToken XML element for the configured profile.

        Returns:
            str: XML fragment with the escaped profile token.
        """
        return '<x:ProfileToken>%s</x:ProfileToken>' % escape(self.profile)

    # ----- read-only operations
    def get_status(self):
        """Read the current PTZ status.

        Returns:
            Status with pan, tilt, zoom and move_pan_tilt; fields the camera does not report stay None
            (an attribute missing from a present element becomes NaN).

        Raises:
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends GetStatus.
        """
        r = self._call('GetStatus', self._tok())
        st = Status()
        pt = next((e for e in r.iter(p.q(p.TT, 'Position'))), None)
        if pt is not None:
            v = pt.find(p.q(p.TT, 'PanTilt'))
            if v is not None:
                st.pan, st.tilt = float(v.get('x', 'nan')), float(v.get('y', 'nan'))
            z = pt.find(p.q(p.TT, 'Zoom'))
            if z is not None:
                st.zoom = float(z.get('x', 'nan'))
        ms = next((e for e in r.iter(p.q(p.TT, 'MoveStatus'))), None)
        if ms is not None and ms.find(p.q(p.TT, 'PanTilt')) is not None:
            st.move_pan_tilt = ms.find(p.q(p.TT, 'PanTilt')).text
        return st

    def get_presets(self):
        """List the camera's PTZ presets.

        Returns:
            list of (token, name) tuples (str, str or None).

        Raises:
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends GetPresets.
        """
        r = self._call('GetPresets', self._tok())
        return [(e.get('token'), e.findtext(p.q(p.TT, 'Name'))) for e in r.iter(p.q(p.PTZ, 'Preset'))]

    def get_nodes(self):
        """Read the PTZ node capabilities.

        Returns:
            NodeInfo describing relative translation spaces, continuous pan/tilt, and absolute zoom/pan-tilt support.

        Raises:
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends GetNodes.
        """
        r = self._call('GetNodes')
        info = NodeInfo()
        for e in r.iter():
            n = p.local(e.tag)
            uri = e.findtext(p.q(p.TT, 'URI')) if n.endswith('Space') else None
            if n == 'RelativePanTiltTranslationSpace' and uri:
                info.relative_spaces.append(uri)
            elif n == 'ContinuousPanTiltVelocitySpace':
                info.continuous_pan_tilt = True
            elif n == 'AbsoluteZoomPositionSpace':
                info.absolute_zoom = True
            elif n == 'AbsolutePanTiltPositionSpace':
                info.absolute_pan_tilt = True
        return info

    def get_profiles(self):
        """List the media profile tokens.

        Returns:
            list of str: profile tokens from the media service.

        Raises:
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends GetProfiles to the media URL.
        """
        r = self._call('GetProfiles', ns=MEDIA, url=self.media_url)
        return [e.get('token') for e in r.iter(p.q(MEDIA, 'Profiles'))]

    def get_snapshot_uri(self):
        """Ask the camera for the snapshot URI of the configured profile.

        Returns:
            str: snapshot URI, stripped.

        Raises:
            CalibrationError: if the camera returns no URI.
            OnvifFault, AuthAbort: propagated from _call.

        Side effects: sends GetSnapshotUri to the media URL.
        """
        r = self._call('GetSnapshotUri', '<x:ProfileToken xmlns:x="%s">%s</x:ProfileToken>' % (MEDIA, escape(self.profile)), ns=MEDIA, url=self.media_url)
        uri = next((e.text for e in r.iter(p.q(p.TT, 'Uri')) if e.text), None)
        if not uri:
            raise CalibrationError('Camera returned no snapshot URI')
        return uri.strip()

    # ----- motion operations (all capped)
    def relative_move(self, pan, tilt):
        """Send a capped RelativeMove in the generic translation space.

        Args:
            pan: generic pan translation, |pan| <= max_step (float).
            tilt: generic tilt translation, |tilt| <= max_step (float).

        Returns:
            xml.etree.ElementTree.Element: parsed response.

        Raises:
            SafetyError: if either value exceeds the cap or is non-finite.
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends RelativeMove (throttled by min_interval); the camera moves.
        """
        self._cap(pan, tilt)
        return self._call('RelativeMove', '<x:ProfileToken>%s</x:ProfileToken><x:Translation><tt:PanTilt x="%.6f" y="%.6f" space="%s"/></x:Translation>'
                          % (escape(self.profile), pan, tilt, p.GENERIC))

    def continuous_move(self, vx, vy, timeout_s):
        """Send a capped ContinuousMove with a camera-side timeout.

        Args:
            vx: generic pan velocity, |vx| <= max_step (float).
            vy: generic tilt velocity, |vy| <= max_step (float).
            timeout_s: seconds after which the camera stops by itself; must be in (0, 8], rounded up to whole seconds (float).

        Returns:
            xml.etree.ElementTree.Element: parsed response.

        Raises:
            SafetyError: if a velocity exceeds the cap or timeout_s is outside (0, 8] or non-finite.
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends ContinuousMove (throttled by min_interval); the camera moves.
        """
        self._cap(vx, vy)
        if not math.isfinite(timeout_s) or not 0 < timeout_s <= 8:
            raise SafetyError('ContinuousMove timeout must be in (0, 8] seconds')
        return self._call('ContinuousMove', '<x:ProfileToken>%s</x:ProfileToken><x:Velocity><tt:PanTilt x="%.6f" y="%.6f" space="%s"/></x:Velocity>'
                          '<x:Timeout>PT%dS</x:Timeout>' % (escape(self.profile), vx, vy, VELOCITY_GENERIC, int(math.ceil(timeout_s))))

    def stop(self):
        """Stop all pan/tilt and zoom motion.

        Returns:
            xml.etree.ElementTree.Element: parsed response.

        Raises:
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends Stop; records last_stop and counts it toward the motion throttle.
        """
        return self._call('Stop', '<x:ProfileToken>%s</x:ProfileToken><x:PanTilt>true</x:PanTilt><x:Zoom>true</x:Zoom>' % escape(self.profile))

    def goto_preset(self, token):
        """Move the camera to a stored preset.

        Args:
            token: preset token (any value, converted to str).

        Returns:
            xml.etree.ElementTree.Element: parsed response.

        Raises:
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends GotoPreset (throttled by min_interval); the camera moves.
        """
        return self._call('GotoPreset', '<x:ProfileToken>%s</x:ProfileToken><x:PresetToken>%s</x:PresetToken>' % (escape(self.profile), escape(str(token))))

    def absolute_move(self, pan=None, tilt=None, zoom=None):
        """Move the camera to an absolute pan/tilt and/or zoom position.

        Args:
            pan: absolute pan position; used only together with `tilt` (float or None).
            tilt: absolute tilt position; used only together with `pan` (float or None).
            zoom: absolute zoom position (float or None).

        Returns:
            xml.etree.ElementTree.Element: parsed response.

        Raises:
            SafetyError: if no complete target was given (neither pan+tilt nor zoom).
            OnvifFault, AuthAbort, CalibrationError: propagated from _call.

        Side effects: sends AbsoluteMove (throttled by min_interval); the camera moves.
        """
        parts = ''
        if pan is not None and tilt is not None:
            parts += '<tt:PanTilt x="%.6f" y="%.6f"/>' % (pan, tilt)
        if zoom is not None:
            parts += '<tt:Zoom x="%.6f"/>' % zoom
        if not parts:
            raise SafetyError('AbsoluteMove needs a target')
        return self._call('AbsoluteMove', '<x:ProfileToken>%s</x:ProfileToken><x:Position>%s</x:Position>' % (escape(self.profile), parts))


# --------------------------------------------------------------------------- measurement records
@dataclass
class Rec:
    """One measurement record of a single commanded move.

    Attributes:
        phase: phase name, 'main' or 'zoom:<level>' (str).
        axis: 'pan' or 'tilt' (str).
        direction: +1 or -1 (int).
        step: commanded generic magnitude (float).
        rep: repeat index (int).
        status: ok, rejected, ignored or failed (str).
        fault: fault or failure description, '' if none (str).
        fov: measured shift along the commanded axis in FOV units (float).
        fov_cross: measured shift on the other axis in FOV units (float).
        frac: same shift as a fraction of the frame dimension (float).
        inliers: RANSAC inlier count (int).
        pc_fov: phase-correlation cross-check in FOV units (float or None).
        onset: seconds from command to first visible motion (float or None).
        settle: seconds from command to last visible motion (float or None).
        pos_delta: change of the camera-reported Position on that axis (float or None).
        ms_during: MoveStatus text sampled while moving (str or None).
    """
    phase: str
    axis: str
    direction: int
    step: float
    rep: int
    status: str = 'ok'          # ok | rejected | ignored | failed
    fault: str = ''
    fov: float = 0.0            # measured shift along the commanded axis, FOV units
    fov_cross: float = 0.0
    frac: float = 0.0           # same shift as a fraction of the frame dimension
    inliers: int = 0
    pc_fov: Optional[float] = None
    onset: Optional[float] = None
    settle: Optional[float] = None
    pos_delta: Optional[float] = None
    ms_during: Optional[str] = None


@dataclass
class Options:
    """Calibration run settings, validated on construction.

    Attributes:
        steps: generic step magnitudes to test (tuple of float, each in (0, max_step]).
        repeats: repeats per direction and step, 1 to 20 (int).
        max_step: hard cap on |generic|, in (0, 0.3] (float).
        min_interval: minimum seconds between motion commands (float).
        spread_threshold: relative spread above which a step is noisy (float).
        noisy_step_limit: noisy steps only count up to this step (float).
        poll_interval: seconds between frame polls while settling (float).
        quiet_s: seconds without motion that count as settled (float).
        max_settle: give-up time while waiting for settle, also the wait after absolute moves (float).
        onset_timeout: seconds to wait for motion to start (float).
        return_preset: preset token to return to at the end, else AbsoluteMove to the start (str or None).
        return_iterations: maximum closed-loop return corrections, 1 to 20 (int).
        return_tolerance: residual fraction of the frame treated as home (float).
        visual_return: whether to run the closed-loop visual return (bool).
        drift_limit: drift fraction of the frame that triggers a correction (float).
        zoom_levels: extra absolute zoom positions to calibrate (tuple of float, each in [0, 1]).
        measure_continuous: whether to measure continuous-move behaviour (bool).
        cont_velocity: generic velocity used for continuous pulses (float).
        cont_durations: pulse durations in seconds (tuple of float, each in (0, 5]).
        mode: 'auto', 'native' or 'continuous' (str).
        dry_run: read-only run with no motion (bool).
    """
    steps: Tuple[float, ...] = (0.015, 0.02, 0.05, 0.1, 0.2, 0.3)
    repeats: int = 2
    max_step: float = 0.3
    min_interval: float = 2.5
    spread_threshold: float = 0.15
    noisy_step_limit: float = 0.1
    poll_interval: float = 0.2
    quiet_s: float = 0.8
    max_settle: float = 6.0
    onset_timeout: float = 2.5
    return_preset: Optional[str] = None
    return_iterations: int = 8
    return_tolerance: float = 0.01
    visual_return: bool = True
    drift_limit: float = 0.2
    zoom_levels: Tuple[float, ...] = ()
    measure_continuous: bool = False
    cont_velocity: float = 0.2
    cont_durations: Tuple[float, ...] = (0.5, 1.0, 1.5)
    mode: str = 'auto'          # auto | native | continuous
    dry_run: bool = False

    def __post_init__(self):
        """Validate every option after construction.

        Returns:
            None.

        Raises:
            ValueError: if a numeric option is non-finite or outside its range, an integer option is not an int in range,
                or steps / cont_durations are empty or contain invalid values (zoom_levels may be empty).
        """
        limits = {'max_step': (0, 0.3), 'min_interval': (0, 60),
                  'spread_threshold': (0, 1), 'noisy_step_limit': (0, 1),
                  'poll_interval': (0, 5), 'quiet_s': (0, 30), 'max_settle': (0, 60),
                  'onset_timeout': (0, 30), 'return_tolerance': (0, .5),
                  'drift_limit': (0, .5), 'cont_velocity': (0, 1)}
        for name, (low, high) in limits.items():
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not low < value <= high:
                raise ValueError('Invalid numeric option: ' + name)
        for name, high in (('repeats', 20), ('return_iterations', 20)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= high:
                raise ValueError('Invalid integer option: ' + name)
        for values, high, name, allow_zero in ((self.steps, self.max_step, 'steps', False),
                (self.cont_durations, 5, 'cont_durations', False), (self.zoom_levels, 1, 'zoom_levels', True)):
            if name != 'zoom_levels' and not values:
                raise ValueError('Empty ' + name)
            for value in values:
                if type(value) not in (int, float) or not math.isfinite(value) or value > high or value < 0 or (value == 0 and not allow_zero):
                    raise ValueError('Invalid ' + name)


# --------------------------------------------------------------------------- analysis (pure functions)
def isotonic(vals):
    """Fit the closest non-decreasing sequence with pool-adjacent-violators.

    Args:
        vals: sequence of numbers (list of float).

    Returns:
        list of float: non-decreasing sequence of the same length (pooled blocks replaced by their mean).
    """
    blocks = []
    for v in vals:
        blocks.append([v, 1])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            s, n = blocks.pop()
            blocks[-1][0] += s
            blocks[-1][1] += n
    out = []
    for s, n in blocks:
        out += [s / n] * n
    return out


def interp(table, x):
    """Interpolate a calibration table at a point.

    Args:
        table: calibration pairs accepted by motion.lookup (list of [fov, generic]).
        x: FOV value to look up (float).

    Returns:
        float: interpolated output from motion.lookup.
    """
    return motion.lookup(table, x)


def collapse_plateau(mags, rel=0.05, absolute=0.002):
    """Drop larger steps whose magnitude equals that of the smaller step kept before them.

    A plateau (bigger command, same measured motion) carries no information for a monotonic table and
    would otherwise create near-duplicate points with unequal +/- entries. The smallest step wins.

    Args:
        mags: mapping step -> measured magnitude (dict of float to float).
        rel: relative tolerance for "equal" (float).
        absolute: absolute tolerance floor for "equal" (float).

    Returns:
        dict: step -> magnitude without the plateau steps.
    """
    out = {}
    for step in sorted(mags):
        if out:
            kept = out[max(out)]
            if abs(mags[step] - kept) <= max(absolute, rel * kept):
                continue
        out[step] = mags[step]
    return out


def _trim_side(points):
    """Cut one side of a table at |x| = 1 by linear interpolation.

    Args:
        points: (x, y) pairs sharing the sign of x, sorted by |x| (list of tuple).

    Returns:
        list of (x, y): points up to |x| = 1; the first point beyond 1 is replaced by the interpolated point at x = +/-1 and later points are dropped.
    """
    out, prev = [], (0.0, 0.0)
    for x, y in points:
        if abs(x) > 1.0:
            t = (1.0 - abs(prev[0])) / (abs(x) - abs(prev[0]))
            out.append((math.copysign(1.0, x), prev[1] + t * (y - prev[1])))
            break
        out.append((x, y))
        prev = (x, y)
    return out


def build_axis(axis, recs, spread_thr=0.15, noisy_step_limit=0.1, min_fov=0.003):
    """Turn the records of one axis (one phase) into table, deadband and minimum_step plus report facts.

    Args:
        axis: 'pan' or 'tilt' (str).
        recs: Rec records for that axis and phase (list of Rec).
        spread_thr: relative spread above which a step is noisy (float).
        noisy_step_limit: noisy steps only count up to this step (float).
        min_fov: records measuring less than this |FOV| are ignored (float).

    Returns:
        dict with keys axis, ok, notes, rejected, ignored; when ok is True also sign, inverted, asymmetric,
        noisy_steps, closed_loop_only, config ({k, deadband, minimum_step, table}), spreads and mags (both per direction).
        ok is False when there are no usable measurements or no step moved reliably in both directions with two successful repeats.
    """
    ok = [r for r in recs if r.status == 'ok' and abs(r.fov) >= min_fov]
    res = {'axis': axis, 'ok': False, 'notes': [], 'rejected': sorted({(r.direction, r.step, r.fault) for r in recs if r.status == 'rejected'}),
           'ignored': sorted({(r.direction, r.step) for r in recs if r.status == 'ignored'})}
    if not ok:
        res['notes'].append('no usable measurements')
        return res
    by = {}
    for r in ok:
        by.setdefault((r.direction, r.step), []).append(r.fov)
    score = sum(d * float(np.mean(v)) for (d, _), v in by.items())
    sign = 1 if score >= 0 else -1
    agree = [d * float(np.mean(v)) * sign > 0 for (d, _), v in by.items()]
    if not all(agree):
        res['notes'].append('inconsistent sign for %d of %d (direction, step) pairs; those are dropped' % (agree.count(False), len(agree)))
    steps = sorted({s for _, s in by})
    mags, spreads = {1: {}, -1: {}}, {1: {}, -1: {}}
    for (d, s), v in by.items():
        m = float(np.mean(v)) * d * sign
        if m <= 0:
            continue
        mags[d][s] = m
        spreads[d][s] = (max(v) - min(v)) / abs(float(np.mean(v))) if len(v) > 1 else 0.0
    for d in (1, -1):    # monotonic in step
        ss = sorted(mags[d])
        for s, m in zip(ss, isotonic([mags[d][s] for s in ss])):
            mags[d][s] = m
    common = [s for s in steps if s in mags[1] and s in mags[-1]]
    judged = [s for s in common if s >= 0.05] or common
    asym = [abs(mags[1][s] - mags[-1][s]) / ((mags[1][s] + mags[-1][s]) / 2) for s in judged]
    asymmetric = bool(asym) and float(np.median(asym)) > 0.10
    sym = {}
    for s in steps:
        v = [mags[d][s] for d in (1, -1) if s in mags[d]]
        if len(v) == 2:
            sym[s] = float(np.mean(v))
    sym = collapse_plateau(sym)
    plateau = {d: collapse_plateau(mags[d]) for d in (1, -1)}
    pts = {1: [], -1: []}
    for d in (1, -1):
        for s in steps:
            m = (plateau[d] if asymmetric else sym).get(s)
            if m is None:
                continue
            pts[d].append((d * sign * m, d * s))
    side_pos = _trim_side(sorted([q for d in (1, -1) for q in pts[d] if q[0] > 0], key=lambda q: q[0]))
    side_neg = _trim_side(sorted([q for d in (1, -1) for q in pts[d] if q[0] < 0], key=lambda q: -q[0]))
    def collapse(side):
        """Merge points of one table side that share the same |x|, keeping the smaller |y|.

        Args:
            side: (x, y) pairs (list of tuple).

        Returns:
            list of (x, y): one point per |x| rounded to 4 decimals.
        """
        points = {}
        for x, y in side:
            key = round(abs(x), 4)
            if key not in points or abs(y) < abs(points[key][1]):
                points[key] = (x, y)
        return list(points.values())
    table = sorted(collapse(side_neg) + [(0.0, 0.0)] + collapse(side_pos))
    clean = []
    for x, y in table:
        x, y = round(x, 4) + 0.0, round(y, 4) + 0.0
        if clean and x <= clean[-1][0]:
            continue
        clean.append([x, y])
    noisy = sorted({s for d in (1, -1) for s, sp in spreads[d].items() if sp > spread_thr and s <= noisy_step_limit})
    reliable = [step for step in common if all(
        len(by[(d, step)]) >= 2 and spreads[d][step] <= spread_thr
        and all(v * d * sign > 0 for v in by[(d, step)])
        and all(r.status == 'ok' for r in recs if r.step == step and r.direction == d)
        for d in (1, -1))]
    if not reliable:
        res['notes'].append('no step moved reliably in both directions with at least two successful repeats')
        return res
    minimum_step = min(reliable)
    deadband = max(mags[d][minimum_step] for d in (1, -1))
    clean = [pair for pair in clean if pair == [0.0, 0.0] or abs(pair[1]) >= minimum_step]
    res.update(ok=True, sign=sign, inverted=(sign < 0), asymmetric=asymmetric, noisy_steps=noisy, closed_loop_only=bool(noisy),
               config={'k': 1.0, 'deadband': round(min(deadband, 1.0), 4), 'minimum_step': round(minimum_step, 4), 'table': clean},
               spreads={d: spreads[d] for d in (1, -1)}, mags={d: mags[d] for d in (1, -1)})
    if asymmetric:
        res['notes'].append('asymmetric up/down (or left/right): separate positive and negative points kept')
    if noisy:
        res['notes'].append('spread above %.0f%% at steps %s: deadband raised, use closed-loop control only' % (spread_thr * 100, noisy))
    if side_pos and abs(side_pos[-1][0]) < 1.0 or side_neg and abs(side_neg[-1][0]) < 1.0:
        res['notes'].append('largest tested step reaches less than FOV 1.0; the proxy clamps larger requests to the last table point')
    return res


def fit_settle(recs_by_axis):
    """Fit settle = base + per_unit * |generic| as an upper envelope plus margin.

    Args:
        recs_by_axis: mapping axis name ('pan' and 'tilt') -> Rec records (dict of str to list of Rec).

    Returns:
        dict of move_status fields (emulate, base_seconds, pan_seconds_per_unit, tilt_seconds_per_unit,
        other_move_seconds), or None if no record has a settle time.
    """
    out, bases, any_data = {}, [], False
    all_settle = []
    for axis, recs in recs_by_axis.items():
        env = {}
        for r in recs:
            if r.status == 'ok' and r.settle is not None:
                env[r.step] = max(env.get(r.step, 0.0), r.settle)
                all_settle.append(r.settle)
        if len(env) >= 1:
            any_data = True
            xs, ys = np.array(sorted(env)), np.array([env[s] for s in sorted(env)])
            if len(xs) >= 3:
                slope, base = np.polyfit(xs, ys, 1)
                slope = max(0.0, float(slope))
                base = float(np.max(ys - slope * xs))     # upper envelope with that slope
            else:
                slope, base = 0.0, float(ys.max())
        else:
            slope, base = None, None
        out[axis] = (slope, base)
        if base is not None:
            bases.append(base)
    if not any_data:
        return None
    margin = 0.3
    return {'emulate': True, 'base_seconds': round(min(30.0, max(0.3, max(bases) + margin)), 2),
            'pan_seconds_per_unit': round(min(30.0, out['pan'][0] or 0.0), 2), 'tilt_seconds_per_unit': round(min(30.0, out['tilt'][0] or 0.0), 2),
            'other_move_seconds': round(min(30.0, max(2.0, 1.5 * max(all_settle))), 2)}


class LiveModel:
    """FOV -> generic lookup built from the records measured so far; used for drift control and the final return.

    Attributes:
        tables: per-axis calibration tables (dict of str to list).
        min_step: per-axis minimum step (dict of str to float).
        fallback: minimum step used when an axis has none (float).
    """

    def __init__(self, recs, min_step_fallback=0.015):
        """Build per-axis tables from measurement records.

        Args:
            recs: Rec records of one phase (list of Rec).
            min_step_fallback: minimum step for axes without a successful fit (float).

        Returns:
            None.
        """
        self.tables, self.min_step = {}, {}
        for axis in AXES:
            b = build_axis(axis, [r for r in recs if r.axis == axis])
            if b['ok']:
                self.tables[axis] = b['config']['table']
                self.min_step[axis] = b['config']['minimum_step']
        self.fallback = min_step_fallback

    def generic_for(self, axis, fov, max_step):
        """Convert a wanted FOV move into a capped generic command.

        Args:
            axis: 'pan' or 'tilt' (str).
            fov: wanted FOV change (float).
            max_step: upper bound on the returned magnitude (float).

        Returns:
            float: signed generic value, at least the axis minimum step and at most max_step in magnitude;
            None if the axis has no table, |fov| is below 1e-4, or the table maps it to 0.
        """
        table = self.tables.get(axis)
        if not table or abs(fov) < 1e-4:
            return None
        g = interp(table, fov)
        if g == 0:
            return None
        ms = self.min_step.get(axis, self.fallback)
        g = math.copysign(max(abs(g), ms), g)
        return math.copysign(min(abs(g), max_step), g)


# --------------------------------------------------------------------------- calibrator
@dataclass
class Settled:
    """Result of waiting for the picture to settle after a move.

    Attributes:
        onset: seconds from the command to the first visible motion (float or None).
        settle: seconds from the command to the last visible motion (float or None).
        frame: last grabbed full frame.
        small: thumbnail of that frame.
        timed_out: True if the wait ended as 'unsettled' or 'no_fresh_frame'.
        ms_during: MoveStatus text sampled during the wait (str or None).
        state: 'settled', 'no_onset', 'no_fresh_frame' or 'unsettled' (str).
    """
    onset: Optional[float]
    settle: Optional[float]
    frame: Any
    small: Any
    timed_out: bool
    ms_during: Optional[str]
    state: str = 'settled'


class Calibrator:
    """Runs the measurement ladders against one camera and builds the calibration result.

    Attributes:
        client: OnvifClient used for all camera commands.
        source: FrameSource providing frames.
        o: Options of the run.
        clock: clock for now()/sleep() (client's clock by default).
        log: callable taking log arguments.
        recs: all Rec records collected (list of Rec).
        phases: records grouped by phase name (dict of str to list of Rec).
        cont_points: per-axis continuous-move points (duration, signed FOV, direction).
        start_status, start_frame: status and frame recorded at the start view.
        mode: 'native' or 'continuous' once chosen.
        return_info: details of the return-home procedure (dict).
        error: description of the error that aborted the run, else None.
    """
    def __init__(self, client, source, opts, clock=None, log=None):
        """Create a calibrator with empty state.

        Args:
            client: OnvifClient for camera commands.
            source: FrameSource for frames.
            opts: validated Options.
            clock: clock with now()/sleep(); defaults to the client's clock.
            log: callable taking log arguments; defaults to a no-op.

        Returns:
            None.
        """
        self.client, self.source, self.o = client, source, opts
        self.clock = clock or client.clock
        self.log = log or (lambda *a: None)
        self.recs: List[Rec] = []
        self.phases: Dict[str, List[Rec]] = {}
        self.cont_points: Dict[str, List[Tuple[float, float, int]]] = {a: [] for a in AXES}
        self.start_status: Optional[Status] = None
        self.start_frame = None
        self.last_status: Optional[Status] = None
        self.node = NodeInfo()
        self.presets = []
        self.motion_thr = 0.35
        self.ignore_frac = 0.0015
        self.noise = {}
        self.mode = None
        self.active_phase = 'main'
        self.movestatus_seen = set()
        self.return_info: Dict[str, Any] = {}
        self.return_budget_s = 20.0
        self.cont_used = False
        self.error = None
        self.frames_grabbed = 0
        self.wh = None
        self.frame_time = None

    # ----- helpers
    def grab(self):
        """Grab one normalised frame and record when it was captured.

        Returns:
            numpy.ndarray: BGR frame no wider than MAX_FRAME_W.

        Side effects: reads from the source; sets frame_time (source capture time, else request midpoint), increments
        frames_grabbed and stores the frame size in wh.
        """
        t0 = self.clock.now()
        self.source.capture_time = None
        img = normalise(self.source.grab())
        t1 = self.clock.now()
        stamp = getattr(self.source, 'capture_time', None)
        # Frame timing is the capture timestamp when the source provides one, else the request midpoint.
        self.frame_time = stamp if stamp is not None else (t0 + t1) / 2.0
        self.frames_grabbed += 1
        self.wh = (img.shape[1], img.shape[0])
        return img

    def safe_status(self):
        """Read the PTZ status, tolerating ONVIF faults.

        Returns:
            Status, or None if the camera answered with an OnvifFault.

        Side effects: sends GetStatus and stores the result in last_status on success.
        """
        try:
            st = self.client.get_status()
            self.last_status = st
            return st
        except OnvifFault:
            return None

    def model(self):
        """Build a LiveModel from the records of the active phase.

        Returns:
            LiveModel.
        """
        return LiveModel([r for r in self.recs if r.phase == self.active_phase])

    # ----- preflight / baseline
    def preflight(self):
        """Check authentication and collect the start position, presets and node capabilities.

        Returns:
            None.

        Raises:
            CalibrationError: if the first GetStatus fails with an ONVIF fault.
            AuthAbort: propagated if authentication is rejected.

        Side effects: sends GetStatus, GetPresets and GetNodes (the last two tolerate faults); sets start_status,
        last_status, presets and node; logs.
        """
        self.log('GetStatus (auth check)')
        try:
            self.start_status = self.client.get_status()
        except OnvifFault as f:
            raise CalibrationError('GetStatus failed (%s). Check --profile (try --profile auto).' % f)
        self.last_status = self.start_status
        for name, fn in (('presets', self.client.get_presets), ('nodes', self.client.get_nodes)):
            try:
                setattr(self, 'presets' if name == 'presets' else 'node', fn())
            except OnvifFault as f:
                self.log('%s unavailable: %s' % (name, f.short()))
        self.log('start position pan=%s tilt=%s zoom=%s; presets=%s; relative spaces=%s' % (
            self.start_status.pan, self.start_status.tilt, self.start_status.zoom, self.presets, self.node.relative_spaces))

    def baseline(self):
        """Measure the static scene to set the motion threshold and noise floor.

        Grabs five frames while the camera is still.

        Returns:
            None.

        Raises:
            CalibrationError: if the scene has too few keypoints (under 100) or too few static matches (under 3).

        Side effects: sleeps between frames; sets motion_thr, ignore_frac, noise and start_frame; logs a warning when static jitter exceeds 0.5% of the frame.
        """
        frames = [self.grab()]
        for _ in range(4):
            self.clock.sleep(self.o.poll_interval)
            frames.append(self.grab())
        sm = [small_gray(f) for f in frames]
        diffs = [frame_motion(a, b) for a, b in zip(sm, sm[1:])]
        self.motion_thr = max(2.5 * max(diffs), 0.25)
        kp = count_keypoints(frames[-1])
        shifts = [estimate_shift(frames[0], f) for f in frames[1:]]
        shifts = [s for s in shifts if s]
        noise = max([max(abs(s.fx), abs(s.fy)) for s in shifts] or [0.0])
        self.ignore_frac = max(0.0015, 4 * noise)
        self.noise = {'static_frame_diff_max': round(max(diffs), 4), 'motion_threshold': round(self.motion_thr, 4), 'keypoints': kp,
                      'static_shift_frac_max': round(noise, 5), 'frame_size': list(self.wh)}
        self.start_frame = frames[-1]
        if kp < 100 or len(shifts) < 3:
            raise CalibrationError('Scene has too few features for tracking (keypoints=%d, static matches=%d). Point the camera at a textured scene.' % (kp, len(shifts)))
        if noise > 0.005:
            self.log('WARNING: static scene jitter %.2f%% of frame; results will be noisy (is something moving in view?)' % (noise * 100))

    # ----- settle tracking
    def wait_settle(self, t_cmd, prev_small, sample_status=True):
        """Poll frames until motion starts and then stays quiet.

        All timing comes from frame capture times. Frames captured before the command was sent are
        stale: they never count as evidence of stillness. Outcome (Settled.state): 'settled',
        'no_onset' (fresh frames never moved), 'no_fresh_frame' (no frame captured after the
        command) or 'unsettled' (still moving at max_settle).

        Args:
            t_cmd: time the command was sent, in the clock's time base (float).
            prev_small: thumbnail taken before the command (numpy.ndarray).
            sample_status: if True, sample the MoveStatus once during the wait (bool).

        Returns:
            Settled with onset and settle times relative to t_cmd, the last frame and thumbnail, a timed_out flag and the state.

        Side effects: sleeps, grabs frames, optionally sends GetStatus and records the MoveStatus in movestatus_seen.
        """
        first = last = None
        ms = None
        sampled = not sample_status
        state = None
        fresh = 0
        frame = small = None
        while True:
            self.clock.sleep(self.o.poll_interval)
            now = self.clock.now()
            frame = self.grab()
            small = small_gray(frame)
            t = self.frame_time
            if t >= t_cmd:
                fresh += 1
                if frame_motion(prev_small, small) > self.motion_thr:
                    first = t if first is None else first
                    last = t
                prev_small = small
            if not sampled:
                sampled = True
                st = self.safe_status()
                ms = st.move_pan_tilt if st else None
                if ms:
                    self.movestatus_seen.add(ms)
            if first is not None and t >= t_cmd and t - last >= self.o.quiet_s:
                state = 'settled'
                break
            if first is None and now - t_cmd >= self.o.onset_timeout:
                state = 'no_onset' if fresh else 'no_fresh_frame'
                break
            if now - t_cmd >= self.o.max_settle:
                state = 'unsettled' if fresh else 'no_fresh_frame'
                break
        return Settled(None if first is None else first - t_cmd, None if last is None else last - t_cmd, frame, small,
                       state in ('unsettled', 'no_fresh_frame'), ms, state)

    # ----- one relative move + measurement
    def do_move(self, phase, axis, d, step, rep):
        """Send one relative move, wait for it to settle and measure the resulting shift.

        Args:
            phase: phase name the record belongs to (str).
            axis: 'pan' or 'tilt' (str).
            d: direction, +1 or -1 (int).
            step: generic magnitude (float).
            rep: repeat index (int).

        Returns:
            tuple (Rec, OnvifFault or None): the record (status ok, rejected, ignored or failed) and the fault when the camera rejected the move.

        Side effects: grabs frames, sends GetStatus and RelativeMove, sleeps while settling, logs; the camera moves.
        """
        rec = Rec(phase, axis, d, step, rep)
        g = d * step
        before = self.grab()
        sb = small_gray(before)
        pos0 = self.safe_status()
        try:
            self.client.relative_move(g if axis == 'pan' else 0.0, g if axis == 'tilt' else 0.0)
        except OnvifFault as f:
            rec.status, rec.fault = 'rejected', f.short() + ('/unsupported' if f.is_unsupported() else '')
            self.log('  %s %+.3f rejected: %s' % (axis, g, f.short()))
            return rec, f
        s = self.wait_settle(self.client.last_cmd, sb)
        rec.onset, rec.settle, rec.ms_during = s.onset, s.settle, s.ms_during
        if s.timed_out:
            rec.status, rec.fault = 'failed', s.state.replace('_', ' ')
            return rec, None
        pos1 = self.safe_status()
        sh = estimate_shift(before, s.frame)
        if sh is None:
            rec.status, rec.fault = 'failed', 'no feature match'
            self.log('  %s %+.3f: no feature match' % (axis, g))
            return rec, None
        fp, ft = sh.fov()
        rec.fov, rec.fov_cross = (fp, ft) if axis == 'pan' else (ft, fp)
        rec.frac = sh.fx if axis == 'pan' else sh.fy
        rec.inliers = sh.inliers
        try:
            pdx, pdy = phase_shift(before, s.frame)
            rec.pc_fov = -2.0 * pdx / sh.w if axis == 'pan' else 2.0 * pdy / sh.h
        except cv2.error:
            pass
        if pos0 and pos1:
            a, b = (pos0.pan, pos1.pan) if axis == 'pan' else (pos0.tilt, pos1.tilt)
            if a is not None and b is not None:
                rec.pos_delta = b - a
        if max(abs(sh.fx), abs(sh.fy)) < self.ignore_frac:
            rec.status = 'ignored'
        self.log('  %s %+.3f -> fov %+.4f (cross %+.4f) inl=%d onset=%s settle=%s' % (
            axis, g, rec.fov, rec.fov_cross, sh.inliers, _f(rec.onset), _f(rec.settle)))
        return rec, None

    # ----- ladders
    def measure_axes(self, phase, ref):
        """Run the step ladder for both axes in one phase.

        Steps ascend, each repeated in both directions with drift control after each repeat. A step ends the
        ladder early when FOV 1.0 is reached or when frames stop overlapping after smaller steps measured fine.

        Args:
            phase: phase name, e.g. 'main' or 'zoom:<level>' (str).
            ref: reference frame for drift control (numpy.ndarray).

        Returns:
            list of Rec: the records of this phase.

        Raises:
            CalibrationError: on a real measurement failure (refuses larger steps).
            _RelativeUnsupported: if the camera does not support RelativeMove and nothing measured successfully.

        Side effects: sets active_phase, appends to phases and recs, moves the camera, logs.
        """
        self.active_phase = phase
        recs = self.phases.setdefault(phase, [])
        for axis in AXES:
            dead = set()
            overlap_limit = False
            for step in sorted(self.o.steps):
                if step > self.o.max_step + 1e-9 or overlap_limit:
                    continue
                done_big = False
                for rep in range(self.o.repeats):
                    if overlap_limit:
                        break
                    for d in (1, -1):
                        if (axis, d, step) in dead:
                            continue
                        rec, fault = self.do_move(phase, axis, d, step, rep)
                        recs.append(rec)
                        self.recs.append(rec)
                        if rec.status == 'failed':
                            # A move too large for the frames to overlap is the expected end of the ladder
                            # once smaller steps measured fine; anything else is a real measurement failure.
                            earlier = any(r.status == 'ok' and r.axis == axis and r.step < step for r in recs)
                            if rec.fault != 'no feature match' or not earlier:
                                raise CalibrationError('Measurement failed; refusing larger steps')
                            self.log('  %s: no frame overlap at step %.3f, undoing it and not escalating' % (axis, step))
                            self.undo_move(axis, d, step)
                            overlap_limit = True
                            break
                        if fault is not None:
                            dead.add((axis, d, step))
                            if fault.is_unsupported() and not any(r.status == 'ok' for r in recs):
                                raise _RelativeUnsupported(fault)
                        elif rec.status == 'ok' and abs(rec.fov) >= 1.0:
                            done_big = True
                    self.drift_control(ref)
                if done_big:
                    self.log('  %s: FOV >= 1.0 reached at step %.3f, skipping larger steps' % (axis, step))
                    break
        return recs

    def undo_move(self, axis, d, step):
        """Blind opposite move of the same size after a measurement that lost frame overlap.

        Args:
            axis: 'pan' or 'tilt' (str).
            d: direction of the move being undone, +1 or -1 (int).
            step: generic magnitude of that move (float).

        Returns:
            None.

        Side effects: sends RelativeMove and sleeps max_settle; the camera moves.
        """
        g = -d * step
        self.client.relative_move(g if axis == 'pan' else 0.0, g if axis == 'tilt' else 0.0)
        self.clock.sleep(self.o.max_settle)

    def drift_control(self, ref):
        """Check the view against a reference and correct it if it drifted too far.

        Args:
            ref: reference frame (numpy.ndarray).

        Returns:
            None.

        Raises:
            CalibrationError: if the overlap with the reference is lost.

        Side effects: grabs a frame; above drift_limit it runs visual_return (camera moves) and logs.
        """
        sh = estimate_shift(ref, self.grab())
        if sh is None:
            raise CalibrationError('Drift check lost overlap; refusing further movement')
        if max(abs(sh.fx), abs(sh.fy)) > self.o.drift_limit:
            self.log('  drift %.1f%%/%.1f%% of frame, correcting' % (sh.fx * 100, sh.fy * 100))
            self.visual_return(ref, 3, 0.03, 'drift')

    # ----- continuous mode
    def measure_continuous(self, phase='cont'):
        """Measure how far the picture moves for timed ContinuousMove pulses.

        Args:
            phase: phase name (str); currently unused.

        Returns:
            None.

        Raises:
            CalibrationError: if a pulse cannot be measured.

        Side effects: sets cont_used, appends (duration, signed FOV, direction) to cont_points, sends ContinuousMove and Stop,
        runs drift control against the start frame, sleeps; the camera moves.
        """
        v = min(self.o.cont_velocity, self.o.max_step)
        self.cont_used = True
        for axis in AXES:
            for T in self.o.cont_durations:
                for rep in range(max(2, self.o.repeats)):
                    for d in (1, -1):
                        before = self.grab()
                        sb = small_gray(before)
                        vx, vy = (d * v, 0.0) if axis == 'pan' else (0.0, d * v)
                        self.client.continuous_move(vx, vy, T + 3)
                        t_sent = self.client.last_cmd
                        self.clock.sleep(max(0.0, T - (self.clock.now() - t_sent)))
                        self.client.stop()
                        t_stop = self.client.last_stop
                        settled = self.wait_settle(t_stop, sb, sample_status=False)
                        sh = estimate_shift(before, settled.frame)
                        if sh is None or settled.timed_out:
                            raise CalibrationError('Continuous measurement failed; refusing further pulses')
                        fp, ft = sh.fov()
                        fov = fp if axis == 'pan' else ft
                        self.cont_points[axis].append((t_stop - t_sent, fov * d, d))
                    self.drift_control(self.start_frame)

    def fit_continuous(self):
        """Fit a linear rate and latency per axis from the continuous pulse points.

        Each direction needs at least 6 points over at least 3 durations, a consistent sign, a positive finite rate, a small
        non-negative latency and a fit within tolerance, including the held-out last point. Both directions must agree on
        sign, rate (within 15%) and latency (within 0.15 s).

        Returns:
            dict: axis -> {sign, rate (FOV per second), latency (seconds), points, direction_fits}; axes without a valid fit are omitted.
        """
        res = {}
        for axis in AXES:
            pts = self.cont_points[axis]
            fits = []
            for direction in (-1, 1):
                side = [(t, f) for t, f, d in pts if d == direction]
                if len(side) < 6 or len(set(t for t, _ in side)) < 3:
                    break
                sign = 1 if sum(f for _, f in side) >= 0 else -1
                if any(f * sign <= 0 for _, f in side):
                    break
                # Last repeat at the largest duration is held out, not fitted.
                train, held = side[:-1], side[-1]
                ts = np.array([t for t, _ in train])
                ys = np.array([f * sign for _, f in train])
                rate, intercept = np.polyfit(ts, ys, 1)
                if rate <= 0 or not np.isfinite(rate):
                    break
                offset = -intercept / rate
                tolerance = max(.01, .15 * float(np.max(ys)))
                if offset < -.05 or offset >= min(ts) or max(abs(ys - (rate * ts + intercept))) > tolerance:
                    break
                if abs(held[1] * sign - (rate * held[0] + intercept)) > tolerance:
                    break
                fits.append((sign, float(rate), max(0., float(offset))))
            if len(fits) != 2 or fits[0][0] != fits[1][0]:
                continue
            rate = (fits[0][1] + fits[1][1]) / 2
            if abs(fits[0][1] - fits[1][1]) / rate > .15 or abs(fits[0][2] - fits[1][2]) > .15:
                continue
            res[axis] = {'sign': fits[0][0], 'rate': rate,
                         'latency': (fits[0][2] + fits[1][2]) / 2,
                         'points': len(pts), 'direction_fits': fits}
        return res

    # ----- return home
    def visual_return(self, ref, iterations, tol, label):
        """Closed-loop: small moves until the feature-matched offset to `ref` is below `tol` of the frame.

        Args:
            ref: reference frame to return to (numpy.ndarray).
            iterations: maximum correction moves (int).
            tol: stop when the residual shift is below this fraction of the frame (float).
            label: name stored in the returned info (str).

        Returns:
            dict with label, iterations, residual, note and (when measured) residual_fx / residual_fy; also appended to return_info['visual'].

        Side effects: grabs frames, sends RelativeMove or continuous pulses, sleeps; the camera moves.
        """
        model = self.model()
        info = {'label': label, 'iterations': 0, 'residual': None, 'note': ''}
        for i in range(iterations + 1):
            sh = estimate_shift(ref, self.grab())
            if sh is None:
                info['note'] = 'lost overlap with the start view'
                break
            res = max(abs(sh.fx), abs(sh.fy))
            info.update(residual=res, residual_fx=sh.fx, residual_fy=sh.fy, iterations=i)
            if res < tol or i == iterations:
                break
            need = (2.0 * sh.fx, -2.0 * sh.fy)       # FOV that moves the content back: negative of the measured one
            if self.mode == 'continuous':
                if not self._pulse_return(need):
                    info['note'] = 'below actuation limit'
                    break
            else:
                gp = model.generic_for('pan', need[0], self.o.max_step)
                gt = model.generic_for('tilt', need[1], self.o.max_step)
                if gp is None and gt is None:
                    info['note'] = 'no calibration data or correction below the minimum step'
                    break
                try:
                    sb = small_gray(self.grab())
                    self.client.relative_move(gp or 0.0, gt or 0.0)
                except OnvifFault as f:
                    info['note'] = 'correction rejected: ' + f.short()
                    break
                self.wait_settle(self.client.last_cmd, sb, sample_status=False)
        self.return_info.setdefault('visual', []).append(info)
        return info

    def _pulse_return(self, need):
        """Correct the view with timed continuous pulses (continuous mode return).

        Args:
            need: wanted FOV change per axis, (pan, tilt) (sequence of float).

        Returns:
            bool: True if at least one pulse was sent; False if no axis needed or allowed a correction.

        Side effects: sends ContinuousMove and Stop, sleeps, consumes return_budget_s; the camera moves.
        """
        fit = self.fit_continuous()
        did = False
        for axis, fov in zip(AXES, need):
            f = fit.get(axis)
            if not f or abs(fov) < 0.01:
                continue
            v = min(self.o.cont_velocity, self.o.max_step) * f['sign'] * (1 if fov > 0 else -1)
            dur = min(5.0, self.return_budget_s, f['latency'] + abs(fov) / f['rate'])
            if dur <= f['latency']:
                break
            self.return_budget_s -= dur
            sb = small_gray(self.grab())
            self.client.continuous_move(v if axis == 'pan' else 0.0, v if axis == 'tilt' else 0.0, dur + 3)
            t0 = self.client.last_cmd
            self.clock.sleep(max(0.0, dur - (self.clock.now() - t0)))
            self.client.stop()
            self.wait_settle(self.client.last_stop, sb, sample_status=False)
            did = True
        return did

    def return_home(self):
        """Stop the camera and bring it back to the start view, recording what was confirmed.

        Runs from `finally` so it must never raise. Stop and the return command are independent and do not depend on frame
        acquisition. Sends nothing if authentication was aborted.

        Returns:
            None. Results are stored in return_info (method, stop_confirmed, home_confirmed, residual_frac, error fields).

        Side effects: sends Stop, GotoPreset or AbsoluteMove, sleeps max_settle, runs the visual return when enabled; the camera moves; resets active_phase to 'main'.
        """
        info = self.return_info
        if self.client.blocked:
            info['method'] = 'none (authentication aborted; sent nothing further)'
            info['stop_confirmed'] = info['home_confirmed'] = False
            return
        # Frame acquisition must never gate either independent cleanup command.
        info['stop_confirmed'] = False
        info['home_confirmed'] = False
        try:
            self.client.stop()
            info['stop_confirmed'] = True
        except Exception as exc:
            info['stop_error'] = str(exc)
        if not self.client.blocked:
            try:
                if self.o.return_preset:
                    info['method'] = 'preset ' + str(self.o.return_preset)
                    self.client.goto_preset(self.o.return_preset)
                elif self.start_status and self.start_status.pan is not None and self.start_status.tilt is not None:
                    info['method'] = 'AbsoluteMove to the recorded start Position'
                    st = self.start_status
                    self.client.absolute_move(st.pan, st.tilt, st.zoom)
                else:
                    raise CalibrationError('No recorded home target')
                # Successful SOAP acceptance alone does not confirm arrival.
                self.clock.sleep(self.o.max_settle)
                status = self.safe_status()
                if status is not None and self.start_status is not None:
                    st = self.start_status
                    info['home_confirmed'] = all(a is not None and b is not None and abs(a - b) <= .02
                                                for a, b in ((status.pan, st.pan), (status.tilt, st.tilt)))
            except Exception as exc:
                info['method_error'] = str(exc)
                self.log('return failed: %s' % exc)
        self.active_phase = 'main'
        if not self.client.blocked and self.o.visual_return and self.start_frame is not None:
            try:
                self.visual_return(self.start_frame, self.o.return_iterations, self.o.return_tolerance, 'final')
            except Exception as exc:
                info['visual_error'] = str(exc)
        v = (info.get('visual') or [{}])[-1]
        info['residual_frac'] = v.get('residual')
        if info['residual_frac'] is not None and info['residual_frac'] <= self.o.return_tolerance:
            info['home_confirmed'] = True

    # ----- orchestration
    def run(self):
        """Run the whole calibration: preflight, baseline, measurements, then always return home.

        Returns:
            None. Results are read afterwards via result() and the stored records.

        Raises:
            CalibrationError: on measurement or setup failure, including RelativeMove unsupported in forced native mode.
            AuthAbort: if authentication is rejected.

        Side effects: moves the camera unless dry_run; picks the mode (auto selects native when relative spaces exist or continuous is unavailable);
        may fall back from native to continuous mode; stores any failure in `error`; return_home runs in `finally`.
        """
        self.preflight()
        self.baseline()
        if self.o.dry_run:
            self.log('dry run: nothing moved')
            return
        if self.o.mode == 'auto':
            self.mode = 'native' if self.node.relative_spaces or not self.node.continuous_pan_tilt else 'continuous'
        else:
            self.mode = self.o.mode
        if self.mode == 'continuous':
            self.o.measure_continuous = True
        try:
            if self.mode == 'native':
                try:
                    self.log('measuring main ladder')
                    self.measure_axes('main', self.start_frame)
                except _RelativeUnsupported as exc:
                    if self.o.mode == 'native':
                        raise CalibrationError('RelativeMove not supported: %s' % exc.fault)
                    self.log('RelativeMove unsupported (%s); switching to continuous mode' % exc.fault.short())
                    self.mode = 'continuous'
                    self.o.measure_continuous = True
            if self.o.measure_continuous:
                self.log('measuring continuous motion')
                self.measure_continuous()
            if self.o.zoom_levels and self.mode == 'native':
                self.measure_zoom_levels()
        except BaseException as exc:
            self.error = '%s: %s' % (type(exc).__name__, exc)
            raise
        finally:
            self.return_home()

    def measure_zoom_levels(self):
        """Measure the step ladder at each requested absolute zoom level.

        Returns:
            None.

        Raises:
            CalibrationError: if the camera reports no zoom Position or a requested zoom was not achieved.

        Side effects: moves the camera with AbsoluteMove, runs measure_axes and a visual return per level, stores records in phases['zoom:<level>']
        (a level equal to the current zoom reuses the main records).
        """
        st = self.start_status
        if st is None or st.zoom is None:
            raise CalibrationError('Camera reports no zoom Position; cannot calibrate zoom levels')
        for z in self.o.zoom_levels:
            if abs(z - st.zoom) < 1e-3:
                self.phases['zoom:%g' % z] = [r for r in self.phases.get('main', [])]
                continue
            self.client.absolute_move(st.pan, st.tilt, st.zoom)
            self.clock.sleep(self.o.max_settle)
            self.log('zoom level %g' % z)
            sb = small_gray(self.grab())
            self.client.absolute_move(zoom=z)
            self.wait_settle(self.client.last_cmd, sb, sample_status=False)
            achieved = self.safe_status()
            if achieved is None or achieved.zoom is None or abs(achieved.zoom - z) > .02:
                raise CalibrationError('Requested zoom was not achieved')
            ref = self.grab()
            self.measure_axes('zoom:%g' % z, ref)
            self.visual_return(ref, 4, 0.03, 'zoom %g' % z)

    # ----- results
    def result(self):
        """Build the calibration config fragment from the measurements.

        Returns:
            tuple (frag, axes, cont): frag is the normalised config dict (calibration, move_status, relative_mode and optionally continuous)
            or None when an axis is incomplete or normalisation fails (report-only); axes maps axis -> build_axis result; cont is the fit_continuous result.

        Side effects: logs when the result is report-only.
        """
        main = self.phases.get('main', [])
        axes = {a: build_axis(a, [r for r in main if r.axis == a], self.o.spread_threshold, self.o.noisy_step_limit) for a in AXES}
        cont = self.fit_continuous() if self.o.measure_continuous else {}
        frag = {'calibration': {}}
        mode = self.mode or 'native'
        for a in AXES:
            if axes[a]['ok']:
                frag['calibration'][a] = axes[a]['config']
            elif mode == 'continuous' and a in cont:
                c = cont[a]
                db = round(min(0.5, max(0.01, c['rate'] * 0.15)), 4)
                frag['calibration'][a] = {'k': 1.0, 'deadband': db, 'minimum_step': 0.0, 'table': []}
        zoom_entries = []
        for key, recs in self.phases.items():
            if not key.startswith('zoom:'):
                continue
            entry = {'zoom': float(key[5:])}
            for a in AXES:
                b = build_axis(a, [r for r in recs if r.axis == a], self.o.spread_threshold, self.o.noisy_step_limit)
                if b['ok']:
                    entry[a] = b['config']
            if len(entry) == 3:
                zoom_entries.append(entry)
        if zoom_entries:
            frag['calibration']['zoom_levels'] = sorted(zoom_entries, key=lambda e: e['zoom'])
        ms = fit_settle({a: [r for r in main if r.axis == a] for a in AXES})
        cb = None
        if cont:
            rates = [cont[a]['rate'] for a in cont]
            lat = max(cont[a]['latency'] for a in cont)
            cb = {'pan_velocity': 0.0, 'tilt_velocity': 0.0, 'pan_units_per_second': 0.0, 'tilt_units_per_second': 0.0}
            v = min(self.o.cont_velocity, self.o.max_step)
            for a in AXES:
                if a in cont:
                    cb[a + '_velocity'] = round(v * cont[a]['sign'], 4)
                    cb[a + '_units_per_second'] = cont[a]['rate']
            cb['latency_s'] = round(lat, 3)
            cb['min_pulse_s'] = round(lat + max(0.05, 0.02 / min(rates)), 3)
            if mode == 'continuous':
                ms = {'emulate': True, 'base_seconds': round(min(30.0, lat + 0.8), 2),
                      'pan_seconds_per_unit': round(min(30.0, 1.0 / cont['pan']['rate']), 2) if 'pan' in cont else 3.0,
                      'tilt_seconds_per_unit': round(min(30.0, 1.0 / cont['tilt']['rate']), 2) if 'tilt' in cont else 3.0,
                      'other_move_seconds': 4.0}
        if ms is None:
            ms = {'emulate': True, 'base_seconds': 1.0, 'pan_seconds_per_unit': 3.0, 'tilt_seconds_per_unit': 3.0, 'other_move_seconds': 4.0}
        frag['move_status'] = ms
        frag['relative_mode'] = mode
        if cb:
            frag['continuous'] = cb
        # Incomplete axes and failed fits are report-only; never invent a working axis.
        if any(a not in frag['calibration'] for a in AXES):
            return None, axes, cont
        if cb and len(cont) != len(AXES):
            if mode == 'continuous':
                return None, axes, cont
            frag.pop('continuous', None)
        try:
            frag = schema.normalize(frag)
            if 'continuous' in frag:
                for a in AXES:
                    frag['continuous'][a]['offset_s'] = cont[a]['latency']
                frag = schema.normalize(frag)
        except ValueError as exc:
            self.log('calibration is report-only: %s' % exc)
            frag = None
        return frag, axes, cont

    def position_report(self):
        """Compare camera-reported Position changes with measured FOV per axis.

        Returns:
            dict: axis -> {changes: False[, note]} when Position is missing or never changed, else {changes: True, position_per_fov,
            correlation, correlation_evidence, note}.
        """
        out = {}
        for a in AXES:
            pts = [(r.pos_delta, r.fov) for r in self.phases.get('main', []) if r.axis == a and r.status == 'ok' and r.pos_delta is not None]
            if not pts:
                out[a] = {'changes': False}
                continue
            dp, fv = np.array([x for x, _ in pts]), np.array([y for _, y in pts])
            if np.max(np.abs(dp)) < 1e-4:
                out[a] = {'changes': False, 'note': 'Position never changed'}
                continue
            slope = float(np.sum(dp * fv) / np.sum(fv * fv))
            r = float(np.corrcoef(dp, fv)[0, 1]) if len(pts) > 2 and np.std(dp) > 0 and np.std(fv) > 0 else None
            out[a] = {'changes': True, 'position_per_fov': round(slope, 5), 'correlation': None if r is None else round(r, 3),
                      'correlation_evidence': bool(r is not None and abs(r) > 0.9), 'note': 'Position correlation is evidence, not proof of physical movement'}
        return out


class _RelativeUnsupported(Exception):
    """Internal signal that the camera does not support RelativeMove.

    Attributes:
        fault: the OnvifFault that revealed it.
    """
    def __init__(self, fault):
        """Store the fault.

        Args:
            fault: the OnvifFault reporting the unsupported operation.

        Returns:
            None.
        """
        Exception.__init__(self, str(fault))
        self.fault = fault


def _f(v):
    """Format an optional number for logs and reports.

    Args:
        v: value in seconds, or None (float or None).

    Returns:
        str: '-' for None, else the value with two decimals.
    """
    return '-' if v is None else '%.2f' % v


# --------------------------------------------------------------------------- report
def build_report(cal, frag, axes, cont, args_summary):
    """Assemble the full machine-readable report of a run.

    Args:
        cal: the finished Calibrator.
        frag: config fragment from Calibrator.result, or None.
        axes: per-axis build_axis results (dict).
        cont: continuous fit results (dict).
        args_summary: run settings to embed (dict).

    Returns:
        dict with settings, mode, noise, per-axis facts, continuous fit, position report, settle statistics, return info, error, commands_sent, config_fragment and measurements.
    """
    pos = cal.position_report()
    rows = []
    for key, recs in cal.phases.items():
        for r in recs:
            rows.append({'phase': key, 'axis': r.axis, 'dir': r.direction, 'step': r.step, 'rep': r.rep, 'status': r.status, 'fault': r.fault,
                         'fov': round(r.fov, 5), 'fov_cross': round(r.fov_cross, 5), 'frac': round(r.frac, 5), 'inliers': r.inliers,
                         'phase_corr_fov': None if r.pc_fov is None else round(r.pc_fov, 5), 'onset_s': r.onset, 'settle_s': r.settle})
    pc_dis = sum(1 for r in cal.recs if r.pc_fov is not None and r.status == 'ok' and abs(r.pc_fov - r.fov) > 0.06)
    per_axis = {}
    for a, b in axes.items():
        per_axis[a] = {k: v for k, v in b.items() if k not in ('mags', 'spreads')}
        if b['ok']:
            per_axis[a]['spread_by_step'] = {str(d): {str(s): round(v, 4) for s, v in b['spreads'][d].items()} for d in (1, -1)}
            per_axis[a]['mean_fov_by_step'] = {str(d): {str(s): round(v, 4) for s, v in b['mags'][d].items()} for d in (1, -1)}
    settles = [r.settle for r in cal.recs if r.settle is not None]
    onsets = [r.onset for r in cal.recs if r.onset is not None]
    return {'settings': args_summary, 'mode': cal.mode, 'noise': cal.noise, 'axes': per_axis, 'continuous_fit': cont, 'position': pos,
            'movestatus_seen_during_motion': sorted(cal.movestatus_seen),
            'settle_s': {'median': float(np.median(settles)) if settles else None, 'max': max(settles) if settles else None,
                         'onset_median': float(np.median(onsets)) if onsets else None, 'resolution_s': cal.o.poll_interval},
            'phase_correlation_disagreements': pc_dis, 'return': cal.return_info, 'error': cal.error, 'commands_sent': len(cal.client.sent),
            'config_fragment': frag, 'measurements': rows}


def markdown_report(rep):
    """Render the report dict as Markdown.

    Args:
        rep: report dict from build_report.

    Returns:
        str: Markdown text ending with a newline.
    """
    L = ['# Calibration report', '']
    L.append('Mode: **%s**. Residual after return: **%s**. Return method: %s.' % (
        rep['mode'], _pct(rep['return'].get('residual_frac')), rep['return'].get('method', 'n/a')))
    if rep.get('error'):
        L.append('\n**Run aborted:** `%s`' % rep['error'])
    L.append('')
    for a, b in rep['axes'].items():
        L.append('## %s' % a)
        if not b['ok']:
            L += ['No usable measurements. ' + '; '.join(b['notes']), '']
            continue
        c = b['config']
        L.append('- Direction: %s (generic + moves content %s Frigate expectation)' % (
            'INVERTED' if b['inverted'] else 'normal', 'against' if b['inverted'] else 'with'))
        L.append('- minimum_step %s, deadband %s, asymmetric: %s, closed_loop_only: %s' % (c['minimum_step'], c['deadband'], b['asymmetric'], b['closed_loop_only']))
        if b['rejected']:
            L.append('- Rejected by camera: ' + ', '.join('%+d x %s (%s)' % (d, s, f) for d, s, f in b['rejected']))
        for n in b['notes']:
            L.append('- ' + n)
        L += ['', '| generic | dir | mean FOV | spread (p2p) |', '|---|---|---|---|']
        for d in ('1', '-1'):
            for s, m in sorted(b['mean_fov_by_step'][d].items(), key=lambda kv: float(kv[0])):
                L.append('| %s | %s | %+.4f | %.1f%% |' % (s, '+' if d == '1' else '-', m, 100 * b['spread_by_step'][d].get(s, 0)))
        L.append('')
    st = rep['settle_s']
    L += ['## Timing', '- Settle median %s s, max %s s, onset median %s s (resolution %.2f s).' % (_f(st['median']), _f(st['max']), _f(st['onset_median']), st['resolution_s']),
          '- MoveStatus seen while moving: %s' % (', '.join(rep['movestatus_seen_during_motion']) or 'none'), '']
    L.append('## Position units')
    for a, v in rep['position'].items():
        L.append('- %s: %s' % (a, json.dumps(v)))
    if rep['continuous_fit']:
        L += ['', '## Continuous', '```json', json.dumps(rep['continuous_fit'], indent=1), '```']
    L += ['', '## Config fragment', '```json', json.dumps(rep['config_fragment'], indent=1), '```', '']
    L += ['## Measurements', '', '| phase | axis | dir | step | rep | status | FOV | cross | settle s |', '|---|---|---|---|---|---|---|---|---|']
    for r in rep['measurements']:
        L.append('| %s | %s | %+d | %s | %d | %s | %+.4f | %+.4f | %s |' % (r['phase'], r['axis'], r['dir'], r['step'], r['rep'], r['status'] + (' ' + r['fault'] if r['fault'] else ''),
                                                                         r['fov'], r['fov_cross'], _f(r['settle_s'])))
    return '\n'.join(L) + '\n'


def _pct(v):
    """Format an optional fraction as a percentage of the frame.

    Args:
        v: fraction of the frame, or None (float or None).

    Returns:
        str: 'n/a' for None, else e.g. '1.25% of frame'.
    """
    return 'n/a' if v is None else '%.2f%% of frame' % (v * 100)


# --------------------------------------------------------------------------- CLI
def parse_args(argv=None):
    """Parse the command-line arguments.

    Args:
        argv: argument list; sys.argv[1:] when None (list of str or None).

    Returns:
        argparse.Namespace with the parsed options.

    Raises:
        SystemExit: on invalid or missing arguments (argparse behaviour).
    """
    ap = argparse.ArgumentParser(description='Measure an ONVIF PTZ camera and write calibration for ptz4frigate.')
    ap.add_argument('--onvif-url', required=True, help='camera ONVIF service URL (e.g. http://192.0.2.10:2020/onvif/service)')
    ap.add_argument('--user', required=True)
    ap.add_argument('--password-env', default='CAMERA_PASSWORD', help='environment variable holding the camera password')
    ap.add_argument('--profile', default='profile_1', help="media profile token, or 'auto' (uses GetProfiles)")
    src = ap.add_mutually_exclusive_group()
    src.add_argument('--snapshot-url', help='HTTP JPEG snapshot (Frigate /api/<cam>/latest.jpg, go2rtc frame.jpeg)')
    src.add_argument('--rtsp-url', help='RTSP URL read with OpenCV')
    src.add_argument('--onvif-snapshot', action='store_true', help='use the camera GetSnapshotUri (default when no other source is given)')
    ap.add_argument('--snapshot-user')
    ap.add_argument('--snapshot-password-env', default='SNAPSHOT_PASSWORD')
    ap.add_argument('--max-step', type=float, default=0.3)
    ap.add_argument('--min-interval', type=float, default=2.5, help='seconds between motion commands')
    ap.add_argument('--steps', default='0.015,0.02,0.05,0.1,0.2,0.3')
    ap.add_argument('--repeats', type=int, default=2)
    ap.add_argument('--spread-threshold', type=float, default=0.15)
    ap.add_argument('--return-preset', help='preset token to GotoPreset at the end (else AbsoluteMove to the recorded start)')
    ap.add_argument('--return-iterations', type=int, default=8)
    ap.add_argument('--return-tolerance', type=float, default=0.01)
    ap.add_argument('--no-visual-return', action='store_true')
    ap.add_argument('--zoom-levels', help='comma-separated absolute zoom positions to calibrate in addition')
    ap.add_argument('--measure-continuous', action='store_true')
    ap.add_argument('--cont-velocity', type=float, default=0.2)
    ap.add_argument('--cont-durations', default='0.5,1.0,1.5')
    ap.add_argument('--mode', choices=('auto', 'native', 'continuous'), default='auto')
    ap.add_argument('--poll-interval', type=float, default=0.2)
    ap.add_argument('--quiet-s', type=float, default=0.8)
    ap.add_argument('--max-settle', type=float, default=6.0)
    ap.add_argument('--dry-run', action='store_true', help='read-only: auth check, status, presets, nodes, frame quality; no motion')
    ap.add_argument('--out', default='calibration_fragment.json')
    ap.add_argument('--report-prefix', help='default: <out without .json>_report')
    return ap.parse_args(argv)


def run(args, clock=None, source=None, log=None):
    """Run a calibration from parsed arguments and write the outputs.

    `source` and `clock` are injectable for tests.

    Args:
        args: parsed arguments from parse_args (argparse.Namespace).
        clock: clock with now()/sleep(); a RealClock when None.
        source: FrameSource; built from the arguments when None.
        log: callable taking log arguments; prints to stderr when None.

    Returns:
        tuple (exit_code, report): exit code 0 on success, 1 on error or unconfirmed return, 3 on an auth failure;
        report is the full report dict, or a short dry-run summary dict when dry_run is set.

    Raises:
        SystemExit: if the password variable is unset, an option is invalid, or --profile auto finds no profile.

    Side effects: reads the camera password from the environment, talks to the camera, moves it unless dry_run, closes the source,
    and (not for dry runs) writes the config fragment (only when the run succeeded and a fragment exists) plus <prefix>.json and <prefix>.md reports.
    """
    log = log or (lambda *a: print(*a, file=sys.stderr, flush=True))
    clock = clock or RealClock()
    password = os.environ.get(args.password_env)
    if not password:
        raise SystemExit('Set the camera password in $%s' % args.password_env)
    client = OnvifClient(args.onvif_url, args.user, password, args.profile, clock, args.max_step, args.min_interval, log=log)
    try:
        opts = Options(steps=tuple(float(x) for x in args.steps.split(',')), repeats=args.repeats, max_step=args.max_step, min_interval=args.min_interval,
                       spread_threshold=args.spread_threshold, poll_interval=args.poll_interval, quiet_s=args.quiet_s, max_settle=args.max_settle,
                       return_preset=args.return_preset, return_iterations=args.return_iterations, return_tolerance=args.return_tolerance,
                       visual_return=not args.no_visual_return,
                       zoom_levels=tuple(float(x) for x in args.zoom_levels.split(',')) if args.zoom_levels else (),
                       measure_continuous=args.measure_continuous, cont_velocity=args.cont_velocity,
                       cont_durations=tuple(float(x) for x in args.cont_durations.split(',')), mode=args.mode, dry_run=args.dry_run)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.profile == 'auto':
        tokens = client.get_profiles()
        if not tokens:
            raise SystemExit('GetProfiles returned no profile')
        client.profile = tokens[0]
        log('profile: %s' % client.profile)
    if source is None:
        if args.snapshot_url:
            source = HttpSnapshotSource(args.snapshot_url, args.snapshot_user, os.environ.get(args.snapshot_password_env))
        elif args.rtsp_url:
            source = RtspSource(args.rtsp_url)
        else:
            source = OnvifSnapshotSource(client, args.user, password)
    if isinstance(source, HttpSnapshotSource):
        source.client = client
    cal = Calibrator(client, source, opts, clock, log)
    code = 0
    try:
        cal.run()
    except AuthAbort as exc:
        log('AUTH FAILURE, aborted without retrying: %s' % exc)
        cal.error = 'AuthAbort: %s' % exc
        code = 3
    except (CalibrationError, _RelativeUnsupported) as exc:
        log('ERROR: %s' % exc)
        cal.error = cal.error or '%s: %s' % (type(exc).__name__, exc)
        code = 1
    finally:
        source.close()
    if opts.dry_run:
        log('dry run summary: %s' % json.dumps(cal.noise))
        return code, {'dry_run': True, 'noise': cal.noise, 'presets': cal.presets, 'nodes': cal.node.__dict__,
                      'start': cal.start_status.__dict__ if cal.start_status else None}
    if not cal.return_info.get('stop_confirmed') or not cal.return_info.get('home_confirmed'):
        code = code or 1
    frag, axes, cont = cal.result()
    summary = {k: (list(v) if isinstance(v, tuple) else v) for k, v in opts.__dict__.items()}
    report = build_report(cal, frag, axes, cont, summary)
    prefix = args.report_prefix or (args.out[:-5] if args.out.endswith('.json') else args.out) + '_report'
    if code == 0 and frag is not None:
        with open(args.out, 'w') as fh:
            json.dump(frag, fh, indent=1)
            fh.write('\n')
        log('wrote %s' % args.out)
    with open(prefix + '.json', 'w') as fh:
        json.dump(report, fh, indent=1)
    with open(prefix + '.md', 'w') as fh:
        fh.write(markdown_report(report))
    log('wrote %s.json / %s.md; residual after return: %s' % (prefix, prefix, _pct(cal.return_info.get('residual_frac'))))
    return code, report


def main(argv=None):
    """Command-line entry point.

    Args:
        argv: argument list; sys.argv[1:] when None (list of str or None).

    Returns:
        None; never returns normally.

    Raises:
        SystemExit: always, with the exit code from run().

    Side effects: see run().
    """
    code, _ = run(parse_args(argv))
    sys.exit(code)


if __name__ == '__main__':
    main()
