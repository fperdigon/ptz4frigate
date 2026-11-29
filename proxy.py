#!/usr/bin/env python3
"""Single-camera ONVIF SOAP bridge. Python standard library only."""
import schema
import motion
import base64
import contextlib
import copy
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SOAP = 'http://www.w3.org/2003/05/soap-envelope'
SOAP11 = 'http://schemas.xmlsoap.org/soap/envelope/'
WSSE = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd'
WSU = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd'
TT = 'http://www.onvif.org/ver10/schema'
PTZ = 'http://www.onvif.org/ver20/ptz/wsdl'
EXT = 'urn:onvif-fov-proxy:capabilities'
FOV = 'http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationSpaceFov'
GENERIC = 'http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace'
DIGEST = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest'
B64 = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary'
VELOCITY_GENERIC = 'http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace'
READ_ONLY = {'GetCapabilities', 'GetServices', 'GetDeviceInformation', 'GetProfiles', 'GetNodes', 'GetNode', 'GetConfigurations', 'GetConfiguration', 'GetConfigurationOptions', 'GetPresets', 'GetStatus', 'GetServiceCapabilities', 'GetSystemDateAndTime', 'GetVideoSources', 'GetOptions', 'GetImagingSettings', 'GetStreamUri', 'GetSnapshotUri'}
for prefix, ns in [('s', SOAP), ('tt', TT), ('tptz', PTZ), ('wsse', WSSE), ('wsu', WSU), ('fov', EXT)]:
    ET.register_namespace(prefix, ns)

def q(ns, name):
    return '{' + ns + '}' + name

def local(tag):
    return tag.rsplit('}', 1)[-1]

class NsElement(ET.Element):
    """Element that remembers the namespace declarations written on it in the source document."""
    nsdecls = None


class _NsTarget:
    def __init__(self):
        self.builder = ET.TreeBuilder(element_factory=NsElement)
        self.pending = []

    def start_ns(self, prefix, uri):
        self.pending.append((prefix or '', uri))

    def start(self, tag, attrib):
        element = self.builder.start(tag, attrib)
        element.nsdecls = dict(self.pending)
        self.pending = []
        return element

    def end(self, tag):
        return self.builder.end(tag)

    def data(self, data):
        self.builder.data(data)

    def close(self):
        return self.builder.close()


def parse(data):
    # Reject DTD/entities, including UTF-16 encodings; ElementTree does not fetch URLs.
    if len(data) > 2_000_000 or b'<!DOCTYPE' in data.upper().replace(b'\x00', b'') or b'<!ENTITY' in data.upper().replace(b'\x00', b''):
        raise ValueError('Unsafe XML')
    parser = ET.XMLParser(target=_NsTarget())
    parser.feed(data)
    return parser.close()


XML_NS = 'http://www.w3.org/XML/1998/namespace'
PREFIXES = {SOAP: 's', SOAP11: 's', TT: 'tt', PTZ: 'tptz', WSSE: 'wsse', WSU: 'wsu', EXT: 'fov'}


def _escape(text, attribute=False):
    text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    if attribute:
        text = text.replace('"', '&quot;').replace('\n', '&#10;').replace('\r', '&#13;').replace('\t', '&#9;')
    return text


def _split(name):
    return name[1:].split('}', 1) if name.startswith('{') else (None, name)


def _write(element, parent, out):
    """Namespace-scope-preserving writer: original declarations stay where they were; missing ones
    are declared on the element that needs them; nothing is declared twice."""
    declared = dict(getattr(element, 'nsdecls', None) or {})
    scope = {**parent, **declared}
    new = {}

    def prefix_for(uri, attribute):
        for prefix, bound in scope.items():
            if bound == uri and not (attribute and prefix == ''):
                return prefix
        wanted = PREFIXES.get(uri, 'ns')
        prefix, n = wanted, 0
        while prefix in scope:
            n += 1
            prefix = '%s%d' % (wanted, n)
        scope[prefix] = new[prefix] = uri
        return prefix

    def qualified(name, attribute):
        uri, local_name = _split(name)
        if uri is None:
            if not attribute and scope.get(''):
                scope[''] = new[''] = ''
            return local_name
        prefix = prefix_for(uri, attribute)
        return prefix + ':' + local_name if prefix else local_name

    tag = qualified(element.tag, False)
    attrs = ' '.join('%s="%s"' % (qualified(k, True), _escape(str(v), True)) for k, v in element.attrib.items())
    emit = {pfx: uri for pfx, uri in {**declared, **new}.items() if parent.get(pfx) != uri}
    decls = ' '.join(('xmlns:%s="%s"' % (pfx, _escape(uri, True)) if pfx else 'xmlns="%s"' % _escape(uri, True))
                     for pfx, uri in emit.items())
    out.append('<' + tag + (' ' + decls if decls else '') + (' ' + attrs if attrs else ''))
    if element.text is None and not len(element):
        out.append('/>')
    else:
        out.append('>')
        if element.text:
            out.append(_escape(element.text))
        for child in element:
            _write(child, scope, out)
            if child.tail:
                out.append(_escape(child.tail))
        out.append('</' + tag + '>')


def soap(body, ns=SOAP):
    root = ET.Element(q(ns, 'Envelope'))
    ET.SubElement(root, q(ns, 'Header'))
    ET.SubElement(root, q(ns, 'Body')).append(body)
    return root

def serialize(root):
    out = []
    _write(root, {'xml': XML_NS}, out)
    return ('<?xml version=\'1.0\' encoding=\'utf-8\'?>' + ''.join(out)).encode('utf-8')

def content_type_for(ns):
    """Content-Type matching what serialize() produces (always UTF-8) for the envelope version."""
    return 'application/soap+xml; charset=utf-8' if ns == SOAP else 'text/xml; charset=utf-8'


def fault_envelope(ns, sender, text):
    """A SOAP fault in the requested envelope version."""
    fault = ET.Element(q(ns, 'Fault'))
    if ns == SOAP11:
        ET.SubElement(fault, 'faultcode').text = 's:Client' if sender else 's:Server'
        ET.SubElement(fault, 'faultstring', {'{' + XML_NS + '}lang': 'en'}).text = text
        return soap(fault, ns)
    code = ET.SubElement(fault, q(ns, 'Code'))
    ET.SubElement(code, q(ns, 'Value')).text = 's:Sender' if sender else 's:Receiver'
    reason = ET.SubElement(fault, q(ns, 'Reason'))
    ET.SubElement(reason, q(ns, 'Text'), {'{' + XML_NS + '}lang': 'en'}).text = text
    return soap(fault, ns)


def sign(root, username, password):
    ns = root.tag[1:].split('}')[0]
    header = root.find(q(ns, 'Header'))
    if header is None:
        header = ET.Element(q(ns, 'Header'))
        root.insert(0, header)
    for child in list(header):
        if child.tag == q(WSSE, 'Security'):
            header.remove(child)
    sec = ET.SubElement(header, q(WSSE, 'Security'), {q(ns, 'mustUnderstand'): '1'})
    token = ET.SubElement(sec, q(WSSE, 'UsernameToken'))
    nonce = os.urandom(24)
    created = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    ET.SubElement(token, q(WSSE, 'Username')).text = username
    ET.SubElement(token, q(WSSE, 'Password'), {'Type': DIGEST}).text = digest
    ET.SubElement(token, q(WSSE, 'Nonce'), {'EncodingType': B64}).text = base64.b64encode(nonce).decode()
    ET.SubElement(token, q(WSU, 'Created')).text = created

class AuthError(Exception):
    pass

class UpstreamRejected(Exception):
    pass

class Busy(Exception):
    pass

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

ONVIF_ERR = 'http://www.onvif.org/ver10/error'
AUTH_FAULTS = {(ONVIF_ERR, 'NotAuthorized'), (WSSE, 'FailedAuthentication'), (WSSE, 'InvalidSecurity'),
               (WSSE, 'InvalidSecurityToken'), (WSSE, 'SecurityTokenUnavailable')}


def fault_codes(root):
    """(namespace URI, local name) of every SOAP fault Code/Subcode value, resolved with the QName's
    in-scope prefixes (SOAP 1.2 Code/Value, nested Subcode/Value, SOAP 1.1 faultcode)."""
    found = []

    def resolve(text, scope):
        prefix, _, name = (text or '').strip().rpartition(':')
        found.append((scope.get(prefix) if prefix else scope.get(''), name))

    def walk(element, scope, in_code):
        scope = {**scope, **(getattr(element, 'nsdecls', None) or {})}
        name = local(element.tag) if isinstance(element.tag, str) else ''
        in_code = in_code or (name in ('Code', 'Subcode', 'faultcode') and in_fault.get('on'))
        if name == 'Fault' and element.tag in (q(SOAP, 'Fault'), q(SOAP11, 'Fault')):
            in_fault['on'] = True
        if in_fault.get('on') and name in ('Value', 'faultcode') and in_code:
            resolve(element.text, scope)
        for child in element:
            walk(child, scope, in_code)
        if name == 'Fault':
            in_fault['on'] = False

    in_fault = {}
    walk(root, {}, False)
    return found


def auth_failure(code, data):
    """True for HTTP 401/403 or a decoded SOAP fault carrying an authentication fault code. Free text
    (preset names, reasons) never counts; an unparseable body is not an auth failure by itself."""
    if code in (401, 403):
        return True
    try:
        return any(c in AUTH_FAULTS for c in fault_codes(parse(data)))
    except (ValueError, ET.ParseError):
        return False


def number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('Non-finite number')
    return value

def validate_config(cfg):
    return schema.normalize(cfg)

def translate(value, axis):
    if 'deadband_fov' in axis:
        return motion.actuate(number(value), axis)
    normalized = schema.migrate_v1({'calibration': {'pan': axis}})['calibration']['pan']
    return motion.actuate(number(value), normalized)


class Gate:
    """One upstream call at a time; a waiting Stop goes before every other waiting call."""

    def __init__(self):
        self.cv = threading.Condition()
        self.busy = False
        self.urgent = 0

    @contextlib.contextmanager
    def hold(self, urgent=False, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        with self.cv:
            if urgent:
                self.urgent += 1
            try:
                while self.busy or (self.urgent and not urgent):
                    left = None if end is None else end - time.monotonic()
                    if left is not None and left <= 0:
                        raise Busy('Upstream busy')
                    self.cv.wait(left)
                self.busy = True
            finally:
                if urgent:
                    self.urgent -= 1
        try:
            yield
        finally:
            with self.cv:
                self.busy = False
                self.cv.notify_all()


REQUEST_BUDGET_S = 30.0
UPSTREAM_TIMEOUT_S = 10.0
CAMERA_TIMEOUT_GRACE_S = 2.0
STOP_ATTEMPTS = 3


class Proxy:
    def __init__(self, cfg, camera_url, public_url, camera_user, camera_password, proxy_user, proxy_password, latch_path=None):
        self.model = validate_config(cfg)
        self.mode = self.model['relative_mode']
        self.cont = self.model.get('continuous') if self.mode == 'continuous' else None
        self.read_only = self.model['read_only']
        self.status_cfg = self.model['move_status']
        self.zoom_levels = sorted(self.model['calibration']['zoom_levels'], key=lambda l: l['zoom'])
        self.zoom = None  # last known absolute zoom position; None = unknown (refreshed by GetStatus)
        self.zoom_reported = True  # False once a GetStatus showed the camera reports no zoom
        self.velocity_space = VELOCITY_GENERIC  # learned from GetConfigurationOptions / GetNodes
        self.pulses = {}  # profile -> pulse currently responsible for the camera (until it finishes)
        self.workers = set()  # done-events of live pulse workers (for idle())
        self.now = time.monotonic  # injectable clocks for tests
        self.wait = lambda cancel, seconds: cancel.wait(max(0., seconds))  # True when cancelled
        self.spawn = lambda fn: threading.Thread(target=fn, daemon=True).start()
        self.camera_url, self.public_url = camera_url, public_url
        self.camera_user, self.camera_password = camera_user, camera_password
        self.proxy_user, self.proxy_password = proxy_user, proxy_password
        self.lock = threading.RLock()  # short critical sections over proxy state only, never I/O
        self.gate = Gate()  # serialises upstream I/O
        self.nonces = {}
        self.moving_until = {}
        self.latch_path = Path(latch_path) if latch_path else None
        self.blocked = bool(self.latch_path and self.latch_path.exists())
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    # ------------------------------------------------------------------ zoom-dependent model
    def bracket(self):
        """(lo, hi, t) zoom levels around the current zoom, or None to use the base tables."""
        levels, zoom = self.zoom_levels, self.zoom
        if not levels or zoom is None:
            return None
        if zoom <= levels[0]['zoom']:
            return levels[0], levels[0], 0.
        if zoom >= levels[-1]['zoom']:
            return levels[-1], levels[-1], 0.
        for lo, hi in zip(levels, levels[1:]):
            if lo['zoom'] <= zoom <= hi['zoom']:
                return lo, hi, (zoom-lo['zoom'])/(hi['zoom']-lo['zoom'])

    def translate_axis(self, value, axis):
        """Translate one FOV value with the pan/tilt table for the current zoom (interpolating the outputs)."""
        b = self.bracket()
        if b is None:
            return motion.actuate(number(value), self.model['calibration'][axis])
        lo, hi, t = b
        a, c = motion.actuate(number(value), lo[axis]), motion.actuate(number(value), hi[axis])
        return a + (c-a)*t

    def deadband(self, axis):
        b = self.bracket()
        if b is None:
            return self.model['calibration'][axis]['deadband_fov']
        lo, hi, t = b
        return lo[axis]['deadband_fov'] + (hi[axis]['deadband_fov']-lo[axis]['deadband_fov'])*t

    def continuous_value(self, axis, key):
        """fov_per_second / offset_s for the current zoom. Magnitudes only (the direction is the axis
        invert flag, identical at every zoom level), so interpolation can never cross zero."""
        base = self.cont[axis][key]
        b = self.bracket()
        if b is None:
            return base
        lo, hi, t = b
        a, c = (level.get('continuous', {}).get(axis, {}).get(key, base) for level in (lo, hi))
        return a + (c - a) * t

    def plan_pulse(self, fov):
        """[(axis, signed velocity, seconds)] sorted by duration; empty when nothing is worth moving.
        seconds = abs(fov) / fov_per_second + offset_s, bounded by max_pulse_s."""
        cont, axes = self.cont, []
        for axis, value in zip(('pan', 'tilt'), fov):
            value = max(-1., min(1., number(value)))
            if abs(value) <= self.deadband(axis):
                continue
            seconds = motion.pulse_duration(value, self.continuous_value(axis, 'fov_per_second'),
                                            self.continuous_value(axis, 'offset_s'), cont['min_pulse_s'], cont['max_pulse_s'])
            if seconds <= 0 or seconds < cont['min_pulse_s']:
                continue
            invert = self.model['calibration'][axis]['invert']
            axes.append((axis, math.copysign(cont[axis]['velocity'], -value if invert else value), seconds))
        return sorted(axes, key=lambda a: a[2])

    # ------------------------------------------------------------------ continuous pulses
    def cancel_pulse(self, profile):
        with self.lock:
            pulse = self.pulses.get(profile)
        if pulse:
            pulse.cancel.set()

    def start_pulse(self, profile, axes):
        """Register a pulse and spawn its worker. The previous pulse keeps responsibility for stopping the
        camera until this pulse's first ContinuousMove succeeds."""
        with self.lock:
            prev = self.pulses.get(profile)
            pulse = SimpleNamespace(cancel=threading.Event(), done=threading.Event(), replaces=prev, active=False)
            self.pulses[profile] = pulse
            self.workers.add(pulse.done)
            self.moving_until[profile] = float('inf')  # MOVING while queued and running
        self.spawn(lambda: self.run_pulse(pulse, profile, axes))

    def is_current(self, pulse, profile):
        return self.pulses.get(profile) is pulse

    def pulse_call(self, pulse, profile, body, urgent=False):
        """One upstream call of a pulse. False when the pulse was superseded before it was sent."""
        with self.gate.hold(urgent, REQUEST_BUDGET_S):
            if pulse.cancel.is_set():
                return False
            if self.blocked:
                raise AuthError('Upstream authentication latched; operator intervention required')
            op = local(body.tag)
            event = {'operation': op, 'pulse': True}
            try:
                code, reply, _ = self.upstream(soap(body), self.mode_action(op))
                fault = any(local(e.tag) == 'Fault' for e in parse(reply).iter())
                event.update(http_status=code, fault=fault)
                if code != 200 or fault:
                    raise UpstreamRejected('Upstream fault')
            except Exception as exc:
                event['error'] = type(exc).__name__
                raise
            finally:
                logging.info(json.dumps(event, separators=(',', ':')))
        return True

    @staticmethod
    def mode_action(op):
        return '"%s/%s"' % (PTZ, op)

    def pulse_body(self, op, profile, velocities=None, timeout_s=None):
        body = ET.Element(q(PTZ, op))
        ET.SubElement(body, q(PTZ, 'ProfileToken')).text = profile
        if op == 'ContinuousMove':
            vel = ET.SubElement(body, q(PTZ, 'Velocity'))
            ET.SubElement(vel, q(TT, 'PanTilt'), {'x': repr(velocities.get('pan', 0.)), 'y': repr(velocities.get('tilt', 0.)), 'space': self.velocity_space})
            # Camera-side bound: the camera stops by itself even if every later Stop is lost.
            ET.SubElement(body, q(PTZ, 'Timeout')).text = 'PT%.2fS' % (timeout_s + CAMERA_TIMEOUT_GRACE_S)
        else:
            ET.SubElement(body, q(PTZ, 'PanTilt')).text = 'true'
            ET.SubElement(body, q(PTZ, 'Zoom')).text = 'false'
        return body

    def final_stop(self, pulse, profile, settle):
        """Stop with bounded recovery. Only a confirmed Stop starts the settle period; a Stop that cannot
        be delivered leaves the status MOVING until the camera-side Timeout has certainly expired."""
        for attempt in range(STOP_ATTEMPTS):
            try:
                if not self.pulse_call(pulse, profile, self.pulse_body('Stop', profile), urgent=True):
                    return False  # superseded: the replacement owns the camera
                with self.lock:
                    if self.is_current(pulse, profile):
                        self.moving_until[profile] = self.now() + self.status_cfg['base_seconds'] if settle else 0
                return True
            except AuthError:
                raise
            except Exception as exc:
                logging.error('pulse stop failed: %s', type(exc).__name__)
                if pulse.cancel.is_set() or self.wait(threading.Event(), 0.25 * 2 ** attempt):
                    return False
        with self.lock:
            if self.is_current(pulse, profile):
                self.moving_until[profile] = self.now() + pulse.camera_timeout + self.status_cfg['base_seconds']
        return False

    def run_pulse(self, pulse, profile, axes):
        """Worker: ContinuousMove, stop the shorter axis early, Stop at the end. A superseded pulse sends
        nothing more; its replacement (or the client command that cancelled it) owns the camera."""
        pulse.camera_timeout = axes[-1][2] + CAMERA_TIMEOUT_GRACE_S
        responsible = False
        try:
            active = {axis: vel for axis, vel, _ in axes}
            try:
                started = self.pulse_call(pulse, profile, self.pulse_body('ContinuousMove', profile, active, axes[-1][2]))
            except AuthError:
                raise
            except UpstreamRejected:
                prev = pulse.replaces
                if prev is not None and not prev.cancel.is_set():
                    with self.lock:  # the camera refused: the previous pulse is still driving it
                        if self.is_current(pulse, profile):
                            self.pulses[profile] = prev
                    return
                responsible = True
                raise
            except Exception:
                responsible = True  # outcome unknown: the camera may be moving
                raise
            if not started:
                return
            t0 = self.now()
            pulse.active = responsible = True
            prev, pulse.replaces = pulse.replaces, None  # release the previous pulse: no chain
            if prev is not None:
                prev.cancel.set()
            for i, (axis, _, seconds) in enumerate(axes):
                if self.wait(pulse.cancel, t0 + seconds - self.now()):
                    return
                if i + 1 < len(axes):
                    del active[axis]
                    if axes[i+1][2] - seconds > 1e-6:
                        if not self.pulse_call(pulse, profile, self.pulse_body('ContinuousMove', profile, {**active, axis: 0.}, axes[-1][2] - seconds)):
                            return
            if self.final_stop(pulse, profile, settle=True):
                responsible = False
        except AuthError:
            logging.error('pulse failed: AuthError')
            with self.lock:
                if self.is_current(pulse, profile):
                    self.moving_until[profile] = 0
        except Exception as exc:
            logging.error('pulse failed: %s', type(exc).__name__)
            if responsible and not pulse.cancel.is_set():
                try:
                    self.final_stop(pulse, profile, settle=pulse.active)
                except Exception as exc2:
                    logging.error('pulse stop failed: %s', type(exc2).__name__)
            else:
                with self.lock:
                    if self.is_current(pulse, profile):
                        self.moving_until[profile] = 0
        finally:
            with self.lock:
                if self.is_current(pulse, profile):
                    del self.pulses[profile]  # completed pulses are released
                pulse.replaces = None
                self.workers.discard(pulse.done)
            pulse.done.set()

    def idle(self, timeout=5):
        """Wait until every pulse worker has finished (tests, shutdown)."""
        with self.lock:
            pending = list(self.workers)
        return all(e.wait(timeout) for e in pending)

    # ------------------------------------------------------------------ requests
    def authenticate(self, root):
        ns = root.tag[1:].split('}')[0]
        tokens = root.findall(f'./{{{ns}}}Header/{{{WSSE}}}Security/{{{WSSE}}}UsernameToken')
        try:
            if len(tokens) != 1:
                raise ValueError()
            t = tokens[0]
            user = t.find(q(WSSE, 'Username')).text
            p = t.find(q(WSSE, 'Password'))
            nonce = base64.b64decode(t.find(q(WSSE, 'Nonce')).text, validate=True)
            created = t.find(q(WSU, 'Created')).text
            stamp = dt.datetime.fromisoformat(created.replace('Z', '+00:00')).timestamp()
            now = time.time()
            if abs(now-stamp) > 300 or len(nonce) < 16 or p.get('Type') != DIGEST:
                raise ValueError()
            expected = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.proxy_password.encode()).digest()).decode()
            if not hmac.compare_digest(user.encode(), self.proxy_user.encode()) or not hmac.compare_digest(p.text or '', expected):
                raise ValueError()
            key = (nonce, created)
            self.nonces = {k: expiry for k, expiry in self.nonces.items() if expiry > now}
            if key in self.nonces or len(self.nonces) >= 10000:
                raise ValueError()
            self.nonces[key] = stamp + 301
        except (ValueError, AttributeError, TypeError, OverflowError):
            raise AuthError('Invalid UsernameToken') from None

    def requested_zoom(self, op, request):
        """Zoom position a successful AbsoluteMove will leave the camera at, if the request names one."""
        try:
            if op == 'AbsoluteMove':
                z = request.find(f'{{{PTZ}}}Position/{{{TT}}}Zoom')
                return number(z.get('x')) if z is not None else None
        except (TypeError, ValueError):
            pass
        return None

    def zoom_effect(self, op, request, result, requested):
        """Keep self.zoom truthful: record what a response proves, forget what a command made unknown."""
        if op == 'GetStatus':
            for pos in result.iter(q(TT, 'Position')):
                z = pos.find(q(TT, 'Zoom'))
                try:
                    if z is not None:
                        self.zoom = number(z.get('x'))
                    elif pos.find(q(TT, 'PanTilt')) is not None:
                        self.zoom_reported = False
                except (TypeError, ValueError):
                    pass
        elif op == 'AbsoluteMove' and requested is not None:
            self.zoom = requested
        elif op == 'GotoPreset':
            self.zoom = None
        elif op == 'ContinuousMove' and request.find(f'{{{PTZ}}}Velocity/{{{TT}}}Zoom') is not None:
            self.zoom = None
        elif op == 'RelativeMove' and request.find(f'{{{PTZ}}}Translation/{{{TT}}}Zoom') is not None:
            self.zoom = None
        elif op == 'Stop' and request.findtext(q(PTZ, 'Zoom'), '').strip().lower() in ('true', '1'):
            self.zoom = None

    def refresh_zoom(self, ns, profile, deadline):
        """Re-read the zoom position when it is unknown and the camera is not mid-move; failure keeps the
        base tables (the documented behaviour for an unknown zoom)."""
        with self.lock:
            if not self.zoom_levels or self.zoom is not None or not self.zoom_reported or self.now() < self.moving_until.get(profile, 0):
                return
        body = ET.Element(q(PTZ, 'GetStatus'))
        ET.SubElement(body, q(PTZ, 'ProfileToken')).text = profile
        try:
            with self.gate.hold(False, deadline - time.monotonic()):
                if self.blocked:
                    raise AuthError('Upstream authentication latched; operator intervention required')
                code, reply, _ = self.upstream(soap(body, ns), self.mode_action('GetStatus'), deadline=deadline)
            result = parse(reply)
            if code == 200 and not any(local(e.tag) == 'Fault' for e in result.iter()):
                with self.lock:
                    self.zoom_effect('GetStatus', body, result, None)
        except AuthError:
            raise
        except Exception as exc:
            logging.error('zoom refresh failed: %s', type(exc).__name__)

    def rewrite_response(self, root, op, profile):
        if op in ('GetNodes', 'GetNode', 'GetConfigurationOptions'):
            for uri in root.iter(q(TT, 'ContinuousPanTiltVelocitySpace')):
                found = uri.findtext(q(TT, 'URI'))
                if found:
                    self.velocity_space = found
                    break
        for element in root.iter():
            if local(element.tag) in ('XAddr', 'XAddrs') and element.text:
                element.text = self.public_url
            for name in list(element.attrib):
                if local(name) in ('XAddr', 'XAddrs'):
                    element.set(name, self.public_url)
        if self.mode == 'continuous' and op in ('GetNodes', 'GetNode', 'GetConfigurationOptions'):
            # The camera has no relative move, so it advertises no translation space: add the FOV one.
            for parent in list(root.iter()):
                if parent.tag in (q(TT, 'Spaces'), q(TT, 'SupportedPTZSpaces')) and parent.find(q(TT, 'RelativePanTiltTranslationSpace')) is None:
                    added = ET.Element(q(TT, 'RelativePanTiltTranslationSpace'))
                    ET.SubElement(added, q(TT, 'URI')).text = FOV
                    for axis in ('XRange', 'YRange'):
                        r = ET.SubElement(added, q(TT, axis))
                        ET.SubElement(r, q(TT, 'Min')).text = '-1'
                        ET.SubElement(r, q(TT, 'Max')).text = '1'
                    after = [i for i, c in enumerate(parent) if local(c.tag) in ('AbsolutePanTiltPositionSpace', 'AbsoluteZoomPositionSpace')]
                    parent.insert(after[-1] + 1 if after else 0, added)
        if op in ('GetNodes', 'GetNode', 'GetConfigurationOptions', 'GetConfigurations'):
            for parent in list(root.iter()):
                spaces = parent.findall(q(TT, 'RelativePanTiltTranslationSpace'))
                if spaces and not any(s.findtext(q(TT, 'URI')) == FOV for s in spaces):
                    generic = next((s for s in spaces if s.findtext(q(TT, 'URI')) == GENERIC), None)
                    if generic is not None:
                        added = copy.deepcopy(generic)
                        added.find(q(TT, 'URI')).text = FOV
                        for axis in ('XRange', 'YRange'):
                            added.find(f'{{{TT}}}{axis}/{{{TT}}}Min').text = '-1'
                            added.find(f'{{{TT}}}{axis}/{{{TT}}}Max').text = '1'
                        parent.insert(list(parent).index(spaces[-1])+1, added)
            # PTZConfiguration has no Spaces field; use its schema extension point.
            if op == 'GetConfigurations':
                for config in root.iter(q(PTZ, 'PTZConfiguration')):
                    ext = config.find(q(TT, 'Extension'))
                    if ext is None:
                        ext = ET.SubElement(config, q(TT, 'Extension'))
                    advertised = ext.find(q(EXT, 'Spaces'))
                    if advertised is not None:
                        continue
                    advertised = ET.SubElement(ext, q(EXT, 'Spaces'))
                    for uri in (GENERIC, FOV):
                        space = ET.SubElement(advertised, q(TT, 'RelativePanTiltTranslationSpace'))
                        ET.SubElement(space, q(TT, 'URI')).text = uri
                        for axis in ('XRange', 'YRange'):
                            r = ET.SubElement(space, q(TT, axis))
                            ET.SubElement(r, q(TT, 'Min')).text = '-1'
                            ET.SubElement(r, q(TT, 'Max')).text = '1'
        if self.status_cfg['emulate']:
            if op == 'GetServiceCapabilities':
                for caps in root.iter(q(PTZ, 'Capabilities')):
                    caps.set('MoveStatus', 'true')
            if op == 'GetStatus':
                for status in root.iter(q(PTZ, 'PTZStatus')):
                    move = status.find(q(TT, 'MoveStatus'))
                    if move is None:
                        move = ET.Element(q(TT, 'MoveStatus'))
                        pos = status.find(q(TT, 'Position'))
                        status.insert(1 if pos is not None else 0, move)
                    pt = move.find(q(TT, 'PanTilt'))
                    if pt is None:
                        pt = ET.Element(q(TT, 'PanTilt'))
                        move.insert(0, pt)
                    pt.text = 'MOVING' if self.now() < self.moving_until.get(profile, 0) else 'IDLE'
        return root

    def upstream(self, root, action=None, signed=True, deadline=None):
        """Send one SOAP request to the camera (caller holds the gate); latch on auth failure. The request
        is always serialised as UTF-8 and the Content-Type is derived from those bytes, never copied."""
        for e in root.iter():
            if local(e.tag) == 'To' and 'addressing' in e.tag:
                e.text = self.camera_url
        if signed:
            sign(root, self.camera_user, self.camera_password)
        headers = {'Content-Type': content_type_for(root.tag[1:].split('}')[0])}
        if action:
            if root.tag == q(SOAP, 'Envelope'):
                headers['Content-Type'] += '; action="%s"' % action.strip('"')
            headers['SOAPAction'] = action
        timeout = UPSTREAM_TIMEOUT_S if deadline is None else max(0.1, min(UPSTREAM_TIMEOUT_S, deadline - time.monotonic()))
        req = urllib.request.Request(self.camera_url, data=serialize(root), headers=headers)
        try:
            response = self.opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            code = response.code
            reply = response.read(2_000_001)
        if auth_failure(code, reply):
            self.blocked = True
            if self.latch_path:
                self.latch_path.write_text('Upstream authentication failed. Resolve credentials before deleting.\n')
            raise AuthError('Upstream authentication failed; no retries')
        return code, reply, None

    def send_stop(self, ns, profile, deadline):
        """Client-visible Stop used when a replacement command has nothing to move (empty plan)."""
        body = ET.Element(q(PTZ, 'Stop'))
        ET.SubElement(body, q(PTZ, 'ProfileToken')).text = profile
        ET.SubElement(body, q(PTZ, 'PanTilt')).text = 'true'
        ET.SubElement(body, q(PTZ, 'Zoom')).text = 'false'
        with self.gate.hold(True, deadline - time.monotonic()):
            if self.blocked:
                raise AuthError('Upstream authentication latched; operator intervention required')
            code, reply, _ = self.upstream(soap(body, ns), self.mode_action('Stop'), deadline=deadline)
            if code != 200 or any(local(e.tag) == 'Fault' for e in parse(reply).iter()):
                raise UpstreamRejected('Upstream fault')
            self.cancel_pulse(profile)
        with self.lock:
            self.moving_until[profile] = self.now() + self.status_cfg['base_seconds']

    def handle(self, data, content_type=None, action=None, meta=None):
        """Handle one client SOAP request. `content_type` is accepted for compatibility but never forwarded;
        `meta['ns']` reports the request's SOAP version so a failure can be answered in kind."""
        deadline = time.monotonic() + REQUEST_BUDGET_S
        meta = {} if meta is None else meta
        root = parse(data)
        if root.tag not in (q(SOAP, 'Envelope'), q(SOAP11, 'Envelope')):
            raise ValueError('Expected SOAP Envelope')
        ns = meta['ns'] = root.tag[1:].split('}')[0]
        body = root.find(q(ns, 'Body'))
        if body is None or len(body) != 1:
            raise ValueError('Expected one SOAP operation')
        request = body[0]
        op = local(request.tag)
        # ONVIF clients may query the clock before authenticating (time-offset discovery).
        has_token = root.find(f'./{{{ns}}}Header/{{{WSSE}}}Security') is not None
        if not (op == 'GetSystemDateAndTime' and not has_token):
            self.authenticate(root)
        is_ptz = request.tag.startswith('{' + PTZ + '}')
        event = {'operation': op}
        try:
            if self.blocked:
                raise AuthError('Upstream authentication latched; operator intervention required')
            if self.read_only and op not in READ_ONLY:
                raise ValueError('Phase 1 read-only guard')
            profile = request.findtext(q(PTZ, 'ProfileToken'), '')
            vector = request.find(f'{{{PTZ}}}Translation/{{{TT}}}PanTilt')
            fov_move = op == 'RelativeMove' and vector is not None and vector.get('space') == FOV
            if op == 'RelativeMove' and self.model['strip_speed']:
                for speed in request.findall(q(PTZ, 'Speed')):
                    request.remove(speed)  # the camera then moves at its own default (full) speed
            if op == 'RelativeMove' and vector is not None and request.find(f'{{{PTZ}}}Translation/{{{TT}}}Zoom') is None:
                # A zero component is exactly zero (never lifted to a minimum step); a move with nothing in it
                # is not forwarded at all (Frigate's calibrate_on_startup sends one and the camera answers 400).
                for att in ('x', 'y'):
                    if abs(number(vector.get(att))) < 1e-6:
                        vector.set(att, '0.0')
                if vector.get('x') == '0.0' and vector.get('y') == '0.0':
                    return self.empty_move(ns, profile, deadline, event)
            if fov_move and self.mode == 'continuous':
                old = [number(vector.get('x')), number(vector.get('y'))]
                self.refresh_zoom(ns, profile, deadline)
                axes = self.plan_pulse(old)
                if axes:
                    self.start_pulse(profile, axes)
                else:
                    self.send_stop_if_moving(ns, profile, deadline)  # an empty plan still replaces a running pulse
                event.update(fov=old, pulse=[[a, v, round(d, 4)] for a, v, d in axes], zoom=self.zoom)
                return 200, content_type_for(ns), serialize(soap(ET.Element(q(PTZ, 'RelativeMoveResponse')), ns))
            if fov_move:
                old = [number(vector.get('x')), number(vector.get('y'))]
                self.refresh_zoom(ns, profile, deadline)
                new = [self.translate_axis(v, axis) for v, axis in zip(old, ('pan', 'tilt'))]
                if request.find(f'{{{PTZ}}}Translation/{{{TT}}}Zoom') is None and not any(new):
                    return self.empty_move(ns, profile, deadline, event)  # inside the deadband: nothing to send
                vector.set('x', str(new[0])); vector.set('y', str(new[1])); vector.set('space', GENERIC)
                event.update(fov=old, generic=new, zoom=self.zoom)
            requested = self.requested_zoom(op, request)
            # A command replaces a running pulse only when it moves pan/tilt (a zoom-only command does not)
            # and only once the camera accepted it; until then the pulse keeps responsibility.
            if op == 'Stop':
                supersedes = request.findtext(q(PTZ, 'PanTilt'), 'true').strip().lower() not in ('false', '0')
            elif op in ('AbsoluteMove', 'ContinuousMove', 'RelativeMove'):
                supersedes = request.find('.//' + q(TT, 'PanTilt')) is not None
            else:
                supersedes = op == 'GotoPreset'
            with self.gate.hold(op == 'Stop', deadline - time.monotonic()):
                if self.blocked:
                    raise AuthError('Upstream authentication latched; operator intervention required')
                code, reply, _ = self.upstream(root, action, op != 'GetSystemDateAndTime' or has_token, deadline)
                result = parse(reply)
                fault = any(local(e.tag) == 'Fault' for e in result.iter())
                accepted = code == 200 and not fault
                if accepted and supersedes:
                    self.cancel_pulse(profile)
            if accepted:
                timing = self.status_cfg
                with self.lock:
                    self.zoom_effect(op, request, result, requested)
                    if op == 'Stop':
                        if supersedes:
                            self.moving_until[profile] = 0
                    elif op in ('RelativeMove', 'AbsoluteMove', 'ContinuousMove', 'GotoPreset'):
                        duration = timing['other_move_seconds']
                        if op == 'RelativeMove' and vector is not None:
                            x, y = abs(number(vector.get('x'))), abs(number(vector.get('y')))
                            pan_s, tilt_s = x*timing['pan_seconds_per_generic_unit'], y*timing['tilt_seconds_per_generic_unit']
                            # Some cameras (Tapo C500) run pan, then tilt: the axes add up instead of overlapping.
                            span = pan_s + tilt_s if timing['sequential_axes'] else max(pan_s, tilt_s)
                            duration = timing['base_seconds'] + span if x or y else 0
                        until = self.now() + duration
                        self.moving_until[profile] = until if supersedes else max(until, self.moving_until.get(profile, 0))
                result = self.rewrite_response(result, op, profile)
            event.update(http_status=code, fault=fault)
            return code, content_type_for(result.tag[1:].split('}')[0]), serialize(result)
        except Exception as exc:
            event['error'] = type(exc).__name__
            raise
        finally:
            if is_ptz:
                logging.info(json.dumps(event, separators=(',', ':')))

    def empty_move(self, ns, profile, deadline, event):
        """RelativeMove with nothing to move: answered locally, status untouched (IDLE unless something else
        moves); it still replaces a running continuous pulse."""
        if self.mode == 'continuous':
            self.send_stop_if_moving(ns, profile, deadline)
        event.update(empty=True)
        return 200, content_type_for(ns), serialize(soap(ET.Element(q(PTZ, 'RelativeMoveResponse')), ns))

    def send_stop_if_moving(self, ns, profile, deadline):
        with self.lock:
            pulse = self.pulses.get(profile)
        if pulse is not None and not pulse.cancel.is_set():
            self.send_stop(ns, profile, deadline)


STATUS_TEXT = {401: 'Authentication rejected; inspect proxy state before retrying',
               400: 'Invalid request or Phase 1 read-only guard',
               502: 'Upstream unavailable; request was not retried',
               503: 'Proxy busy; request was not forwarded',
               504: 'Upstream busy; request was not forwarded'}


class Handler(BaseHTTPRequestHandler):
    timeout = 15  # applied to the connection in setup(), i.e. before the request line is parsed

    def log_message(self, *args):
        pass  # Never log URLs, SOAP bodies, tokens, or upstream fault text.

    def read_body(self, length, deadline):
        chunks = []
        while length > 0:
            if time.monotonic() > deadline:
                raise ValueError('Request body too slow')
            chunk = self.rfile.read(min(length, 65536))
            if not chunk:
                raise ValueError('Truncated request body')
            chunks.append(chunk)
            length -= len(chunk)
        return b''.join(chunks)

    def do_POST(self):
        meta = {}
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 2_000_000 or self.headers.get('Transfer-Encoding'):
                raise ValueError('Invalid request length')
            raw = self.read_body(length, time.monotonic() + REQUEST_BUDGET_S)
            code, ctype, reply = self.server.proxy.handle(raw, self.headers.get('Content-Type'), self.headers.get('SOAPAction'), meta)
        except Exception as exc:
            logging.debug('request failed: %s', type(exc).__name__)
            code = (401 if isinstance(exc, AuthError) else 400 if isinstance(exc, (ValueError, ET.ParseError))
                    else 504 if isinstance(exc, Busy) else 502)
            ns = meta.get('ns', SOAP)
            reply, ctype = serialize(fault_envelope(ns, code < 500, STATUS_TEXT[code])), content_type_for(ns)
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_GET(self):
        # Liveness only, never contacts camera.
        code = 200 if self.path == '/healthz' and not self.server.proxy.blocked else 503
        self.send_response(code); self.end_headers(); self.wfile.write(b'OK' if code == 200 else b'Unavailable')


class BoundedServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard cap on concurrent connections; the rest get an immediate 503."""
    daemon_threads = True
    max_clients = 32

    def __init__(self, address, handler, max_clients=None):
        self.slots = threading.BoundedSemaphore(max_clients or self.max_clients)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    cfg = json.loads(Path(os.environ.get('CONFIG_FILE', '/app/config.json')).read_text())
    server = BoundedServer(('0.0.0.0', int(os.environ.get('PORT', '8899'))), Handler)
    server.proxy = Proxy(cfg, os.environ['CAMERA_URL'], os.environ['PUBLIC_URL'], os.environ['CAMERA_USER'], os.environ['CAMERA_PASSWORD'], os.environ['PROXY_USER'], os.environ['PROXY_PASSWORD'], os.environ.get('AUTH_LATCH_FILE', '/state/auth-failed'))
    logging.info('onvif-fov-proxy started read_only=%s', server.proxy.read_only)
    server.serve_forever()

if __name__ == '__main__':
    main()
