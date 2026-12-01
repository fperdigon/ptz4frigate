import math
import copy
import sys
import io
from types import SimpleNamespace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import proxy as p
from tests.support.scripted import ScriptedCamera, response

HERE = Path(__file__).parent / 'fixtures'

def request(op, inner='', ns=p.PTZ, user='client', password='client-secret'):
    """Build a signed SOAP request for a PTZ operation.

    Args:
        op: operation element name (str), e.g. "GetStatus".
        inner: XML string placed inside the operation element.
        ns: namespace URI of the operation element (default PTZ).
        user: WS-Security username (str).
        password: WS-Security password (str).

    Returns:
        bytes of the serialized, WS-Security signed SOAP envelope.
    """
    root = p.soap(ET.fromstring(f'<p:{op} xmlns:p="{ns}" xmlns:tt="{p.TT}">{inner}</p:{op}>'))
    p.sign(root, user, password)
    return p.serialize(root)


SPACE = f'<tt:RelativePanTiltTranslationSpace><tt:URI>{p.GENERIC}</tt:URI><tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange><tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange></tt:RelativePanTiltTranslationSpace>'
STATUS = '<p:PTZStatus><tt:Position><tt:PanTilt x="0.2" y="0.1"/></tt:Position><tt:UtcTime>2026-11-29T10:00:00Z</tt:UtcTime></p:PTZStatus>'

class Camera(BaseHTTPRequestHandler):
    """Scripted fake camera HTTP handler that delegates each POST to server.scripted."""
    def log_message(self, *args):
        """Suppress request logging.

            Args:
                *args: ignored log arguments.

            Returns:
                None.
        """
        pass
    def do_POST(self):
        """Answer a POST by passing the raw body and headers to the scripted camera.

            Returns:
                None; writes the scripted status code and SOAP payload to the socket.

            Side effects: reads the request body and writes the HTTP response.
        """
        raw = self.rfile.read(int(self.headers['Content-Length']))
        code, payload = self.server.scripted.respond(raw, self.headers.items())
        self.send_response(code); self.send_header('Content-Type', 'application/soap+xml'); self.end_headers(); self.wfile.write(payload)

class Base(unittest.TestCase):
    """Base test case that builds a Proxy wired to a ScriptedCamera and a temp latch dir."""
    def setUp(self):
        """Load the fixture config, create a temp dir and scripted camera, and build the proxy.

            Side effects: creates a temporary directory.
        """
        self.cfg = json.loads((HERE / 'config.json').read_text())
        self.cfg['read_only'] = False
        self.temp = tempfile.TemporaryDirectory()
        self.camera = ScriptedCamera()
        self.build()
    def build(self):
        """Construct self.proxy from self.cfg with a scripted opener and instant, deterministic waits.

            Side effects: replaces self.proxy.
        """
        self.proxy = p.Proxy(self.cfg, 'http://fake-camera/onvif/service', 'http://proxy:8899/onvif/service', 'admin', 'camera-secret', 'client', 'client-secret', Path(self.temp.name)/'auth-failed')
        self.proxy.opener = self.camera
        self.proxy.wait = lambda cancel, seconds: cancel.is_set()  # instant, deterministic pulses
    def tearDown(self):
        """Idle the proxy and remove the temp directory.

            Side effects: waits for pulse workers, deletes the temp dir.
        """
        self.proxy.idle()
        self.temp.cleanup()
    def call(self, op, inner='', **kwargs):
        """Send a signed request through the proxy handler.

            Args:
                op: operation name (str).
                inner: XML string inside the operation element.
                **kwargs: forwarded to request() (ns, user, password).

            Returns:
                The proxy's (status code, content type, body) response tuple.
        """
        return self.proxy.handle(request(op, inner, **kwargs), 'application/soap+xml; action="test"', 'test')

class Tests(Base):
    """Tests for the proxy in native relative mode: auth, conversion, passthrough, status and HTTP handling."""
    def test_auth_replay_wrong_password_stale(self):
        """Verify a replayed nonce, a wrong password and a stale Created timestamp each raise AuthError without reaching the camera."""
        raw = request('GetStatus')
        self.proxy.handle(raw, 'application/soap+xml')
        with self.assertRaises(p.AuthError): self.proxy.handle(raw, 'application/soap+xml')
        with self.assertRaises(p.AuthError): self.call('GetStatus', password='wrong')
        root = p.parse(request('GetStatus'))
        root.find('.//' + p.q(p.WSU, 'Created')).text = '2000-01-01T00:00:00Z'
        with self.assertRaises(p.AuthError): self.proxy.handle(p.serialize(root), 'application/soap+xml')
        self.assertEqual(len(self.camera.requests), 1)
    def test_nodes_options_advertisement(self):
        """Verify GetNodes, GetNode and GetConfigurationOptions advertise the generic and FOV spaces once, even when rewritten twice."""
        for op, inner in [('GetNodes', f'<p:PTZNode token="n"><tt:SupportedPTZSpaces>{SPACE}</tt:SupportedPTZSpaces></p:PTZNode>'), ('GetNode', f'<p:PTZNode token="n"><tt:SupportedPTZSpaces>{SPACE}</tt:SupportedPTZSpaces></p:PTZNode>'), ('GetConfigurationOptions', f'<p:PTZConfigurationOptions><tt:Spaces>{SPACE}</tt:Spaces></p:PTZConfigurationOptions>')]:
            self.camera.responses[op] = (200, response(op, inner))
            root = p.parse(self.call(op)[2])
            self.assertEqual([e.text for e in root.iter(p.q(p.TT, 'URI'))], [p.GENERIC, p.FOV])
            twice = self.proxy.rewrite_response(root, op, '')
            self.assertEqual(len(list(twice.iter(p.q(p.TT, 'RelativePanTiltTranslationSpace')))), 2)
    def test_configurations_extension(self):
        """Verify GetConfigurations responses gain the Spaces extension element."""
        self.camera.responses['GetConfigurations'] = (200, response('GetConfigurations', '<p:PTZConfiguration token="c"><tt:Name>PTZ</tt:Name><tt:UseCount>1</tt:UseCount><tt:NodeToken>n</tt:NodeToken></p:PTZConfiguration>'))
        root = p.parse(self.call('GetConfigurations')[2])
        self.assertIsNotNone(root.find('.//' + p.q(p.EXT, 'Spaces')))
    def test_xaddr_and_preset_whitespace(self):
        """Verify camera XAddr values are rewritten to the proxy URL while RTSP URIs and preset names with trailing whitespace pass through unchanged."""
        for op in ('GetCapabilities', 'GetServices'):
            self.camera.responses[op] = (200, response(op, '<tt:Media XAddr="http://camera/a"/><tt:XAddr>http://camera/b</tt:XAddr><tt:Uri>rtsp://camera/stream</tt:Uri>'))
            root = p.parse(self.call(op)[2])
            self.assertEqual(root.find('.//' + p.q(p.TT, 'XAddr')).text, self.proxy.public_url)
            self.assertEqual(root.find('.//' + p.q(p.TT, 'Media')).get('XAddr'), self.proxy.public_url)
            self.assertEqual(root.find('.//' + p.q(p.TT, 'Uri')).text, 'rtsp://camera/stream')
        self.camera.responses['GetPresets'] = (200, response('GetPresets', '<p:Preset token="1"><tt:Name>Front Door </tt:Name></p:Preset>'))
        self.assertEqual(p.parse(self.call('GetPresets')[2]).find('.//' + p.q(p.TT, 'Name')).text, 'Front Door ')
    def test_relative_conversion_clamp_speed_zoom(self):
        """Verify an FOV RelativeMove is converted with calibration, clamped to the generic range, and keeps its zoom and speed values."""
        self.cfg['calibration']['pan']['k'] = 3
        self.cfg['calibration']['tilt']['k'] = .2
        self.build()
        self.call('RelativeMove', f'<p:ProfileToken>profile_1</p:ProfileToken><p:Translation><tt:PanTilt x="0.5" y="-0.5" space="{p.FOV}"/><tt:Zoom x="0.1"/></p:Translation><p:Speed><tt:PanTilt x="1" y="1"/></p:Speed>')
        sent = self.camera.requests[-1]
        pt = sent.find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt')
        self.assertEqual(pt.attrib, {'x': '1.0', 'y': '-0.1', 'space': p.GENERIC})
        self.assertEqual(sent.find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}Zoom').get('x'), '0.1')
        self.assertEqual(sent.find(f'{{{p.PTZ}}}Speed/{{{p.TT}}}PanTilt').get('x'), '1')
    def test_passthrough_operations(self):
        """Verify non-rewritten operations are forwarded to the camera byte-for-byte with the original SOAPAction."""
        for op in ('GotoPreset', 'GetPresets', 'Stop', 'ContinuousMove', 'AbsoluteMove', 'GetProfiles', 'GetDeviceInformation', 'GetVideoSources', 'GetSystemDateAndTime'):
            inner = '<p:ProfileToken>profile_1</p:ProfileToken><p:PresetToken>5</p:PresetToken>'
            self.call(op, inner)
            expected = p.parse(request(op, inner)).find(p.q(p.SOAP, 'Body'))[0]
            self.assertEqual(p.serialize(self.camera.requests[-1]), p.serialize(expected))
        self.assertEqual(self.camera.headers_seen[-1]['Soapaction'], 'test')
    def test_piecewise_deadband_minimum_and_invalid(self):
        """Verify translate applies deadband, minimum step and piecewise table interpolation and rejects NaN input and non-monotonic tables."""
        axis = {'k': .1, 'deadband': .05, 'minimum_step': .02, 'table': []}
        self.assertEqual(p.translate(.04, axis), 0)
        self.assertEqual(p.translate(-.1, axis), -.02)
        axis['table'] = [[-1, -.8], [0, 0], [.5, .1], [1, .7]]
        self.assertAlmostEqual(p.translate(.75, axis), .4)
        self.assertAlmostEqual(p.translate(-.5, axis), -.4)
        with self.assertRaises(ValueError): p.translate('nan', axis)
        self.cfg['calibration']['pan']['table'] = [[1, 1], [0, 0]]
        with self.assertRaises(ValueError): p.validate_config(self.cfg)
    def test_move_status_and_capabilities(self):
        """Verify emulated MoveStatus reports MOVING after a relative move and IDLE after expiry, GotoPreset or Stop, and capabilities advertise MoveStatus."""
        self.cfg['move_status']['emulate'] = True
        self.build()
        self.camera.responses['GetStatus'] = (200, response('GetStatus', STATUS))
        self.camera.responses['GetServiceCapabilities'] = (200, response('GetServiceCapabilities', '<p:Capabilities MoveStatus="false"/>'))
        root = p.parse(self.call('GetServiceCapabilities')[2])
        self.assertEqual(root.find('.//' + p.q(p.PTZ, 'Capabilities')).get('MoveStatus'), 'true')
        inner = '<p:ProfileToken>profile_1</p:ProfileToken>'
        def status():
            """Return the parsed GetStatus response for profile_1."""
            return p.parse(self.call('GetStatus', inner)[2])
        self.assertEqual(status().find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text, 'IDLE')
        self.call('RelativeMove', inner + f'<p:Translation><tt:PanTilt x=".2" y="0" space="{p.FOV}"/></p:Translation>')
        r = status()
        self.assertEqual(r.find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text, 'MOVING')
        self.assertIsNone(r.find('.//' + p.q(p.TT, 'Zoom')))
        self.proxy.moving_until['profile_1'] = time.monotonic()-1
        self.assertEqual(status().find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text, 'IDLE')
        self.call('GotoPreset', inner)
        self.call('Stop', inner)
        self.assertEqual(self.proxy.moving_until['profile_1'], 0)
    def test_auth_failure_latch_and_fault_passthrough(self):
        """Verify an upstream authentication fault latches the proxy so later calls fail without contacting the camera."""
        fault = auth_fault()
        self.camera.responses['GetStatus'] = (500, fault)
        with self.assertRaises(p.AuthError): self.call('GetStatus')
        with self.assertRaises(p.AuthError): self.call('GetStatus')
        self.assertEqual(len(self.camera.requests), 1)
        self.assertTrue(self.proxy.latch_path.exists())
    def test_http_401_latch(self):
        """Verify an HTTP 401 from the camera raises AuthError and blocks the proxy."""
        self.camera.responses['GetStatus'] = (401, b'Unauthorized')
        with self.assertRaises(p.AuthError): self.call('GetStatus')
        self.assertTrue(self.proxy.blocked)
    def test_read_only_guard_and_xml_rejection(self):
        """Verify read-only mode rejects RelativeMove without contacting the camera and DOCTYPE XML is rejected."""
        self.cfg['read_only'] = True
        self.build()
        with self.assertRaises(ValueError): self.call('RelativeMove')
        self.assertEqual(len(self.camera.requests), 0)
        with self.assertRaises(ValueError): p.parse(b'<!DOCTYPE x><x/>')
    def test_fault_does_not_start_timer(self):
        """Verify a camera fault response is returned as is and does not start the moving timer."""
        fault = p.serialize(p.soap(ET.Element(p.q(p.SOAP, 'Fault'))))
        self.camera.responses['GotoPreset'] = (500, fault)
        self.assertEqual(self.call('GotoPreset')[0], 500)
        self.assertEqual(self.proxy.moving_until, {})
    def test_native_status_generic_move_and_qname(self):
        """Verify native mode adds no MoveStatus, forwards generic-space moves unchanged and preserves the ter namespace prefix."""
        self.camera.responses['GetStatus'] = (200, response('GetStatus', STATUS))
        root = p.parse(self.call('GetStatus')[2])
        self.assertIsNone(root.find('.//' + p.q(p.TT, 'MoveStatus')))
        inner = f'<p:Translation><tt:PanTilt x=".2" y="-.4" space="{p.GENERIC}"/></p:Translation>'
        self.call('RelativeMove', inner)
        self.assertEqual(self.camera.requests[-1].find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt').get('x'), '.2')
        raw = b'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:ter="http://www.onvif.org/ver10/error"><s:Body><s:Fault><s:Code><s:Value>ter:InvalidArgVal</s:Value></s:Code></s:Fault></s:Body></s:Envelope>'
        self.assertIn(b'xmlns:ter="http://www.onvif.org/ver10/error"', p.serialize(p.parse(raw)))

    def test_http_handler_without_sockets(self):
        """Verify the HTTP handler serves a SOAP POST over a fake socket with 200 OK and one camera request."""
        class Socket:
            """Minimal socket stand-in feeding fixed input bytes and capturing output."""
            def __init__(self, raw):
                """Store the request bytes and create the output buffer.

                        Args:
                            raw: bytes served as the incoming HTTP request.
                """
                self.input = io.BytesIO(raw)
                self.output = io.BytesIO()
            def makefile(self, *args):
                """Return the input buffer as the socket file object."""
                return self.input
            def sendall(self, data):
                """Capture bytes written by the handler."""
                self.output.write(data)
            def settimeout(self, value):
                """Ignore timeout configuration."""
                pass
        raw = request('GetNodes')
        conn = Socket(b'POST /onvif/device_service HTTP/1.0\r\nContent-Type: application/soap+xml\r\nContent-Length: ' + str(len(raw)).encode() + b'\r\n\r\n' + raw)
        p.Handler(conn, ('127.0.0.1', 12345), SimpleNamespace(proxy=self.proxy))
        self.assertIn(b'200 OK', conn.output.getvalue())
        self.assertEqual(len(self.camera.requests), 1)

    def test_http_proxy_end_to_end(self):
        """Verify the real HTTP server answers healthz, relays a valid SOAP request to the camera and returns 401 for a bad password."""
        try:
            server = ThreadingHTTPServer(('127.0.0.1', 0), p.Handler)
        except PermissionError:
            self.skipTest('Sandbox denies loopback sockets')
        camera = ThreadingHTTPServer(('127.0.0.1', 0), Camera)
        camera.scripted = self.camera
        threading.Thread(target=camera.serve_forever, daemon=True).start()
        self.proxy.camera_url = f'http://127.0.0.1:{camera.server_port}/onvif/service'
        self.proxy.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), p.NoRedirect())
        server.proxy = self.proxy
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            with urllib.request.urlopen(url+'/healthz') as r: self.assertEqual(r.status, 200)
            req = urllib.request.Request(url+'/onvif/device_service', data=request('GetNodes'), headers={'Content-Type': 'application/soap+xml'})
            with urllib.request.urlopen(req) as r: self.assertEqual(r.status, 200)
            req = urllib.request.Request(url+'/onvif/service', data=request('GetNodes', password='bad'))
            with self.assertRaises(urllib.error.HTTPError) as e: urllib.request.urlopen(req)
            self.assertEqual(e.exception.code, 401)
            self.assertEqual(len(self.camera.requests), 1)
        finally:
            server.shutdown(); server.server_close()
            camera.shutdown(); camera.server_close()


def auth_fault(encoding='utf-8', code='ter:NotAuthorized', ter=p.ONVIF_ERR):
    """Build a SOAP auth-failure fault response.

    Args:
        encoding: XML declaration and byte encoding (str).
        code: fault subcode value (str).
        ter: namespace URI bound to the ter prefix.

    Returns:
        bytes of the fault envelope encoded with the given encoding.
    """
    raw = ('<?xml version="1.0" encoding="%s"?><s:Envelope xmlns:s="%s" xmlns:ter="%s"><s:Body><s:Fault><s:Code>'
           '<s:Value>s:Sender</s:Value><s:Subcode><s:Value>%s</s:Value></s:Subcode></s:Code>'
           '<s:Reason><s:Text xml:lang="en">Sender not Authorized</s:Text></s:Reason></s:Fault></s:Body></s:Envelope>' % (encoding, p.SOAP, ter, code))
    return raw.encode(encoding)

CONT = {'pan_velocity': 0.5, 'tilt_velocity': 0.5, 'pan_units_per_second': 0.5, 'tilt_units_per_second': -0.25, 'latency_s': 0.0, 'min_pulse_s': 0.05}
PROFILE = '<p:ProfileToken>profile_1</p:ProfileToken>'

def fov_move(x, y, extra=''):
    """Build a RelativeMove body with an FOV-space pan/tilt translation.

    Args:
        x: pan FOV offset (number).
        y: tilt FOV offset (number).
        extra: extra XML appended inside the Translation element.

    Returns:
        XML string with ProfileToken and Translation.
    """
    return PROFILE + f'<p:Translation><tt:PanTilt x="{x}" y="{y}" space="{p.FOV}"/>{extra}</p:Translation>'

class ContinuousTests(Base):
    """Tests for continuous relative mode: timed ContinuousMove pulses followed by Stop."""
    def setUp(self):
        """Configure continuous mode with emulated move status and a controllable fake clock."""
        super().setUp()
        self.cfg.update(relative_mode='continuous', continuous=dict(CONT))
        self.cfg['move_status']['emulate'] = True
        self.build()
        self.waits = []
        self.clock = [100.]
        self.proxy.now = lambda: self.clock[0]
        self.proxy.wait = self.advancing_wait
    def advancing_wait(self, cancel, seconds):
        """Fake scheduler: a wait records its length and advances the fake clock by it."""
        self.waits.append(round(seconds, 6))
        if not cancel.is_set():
            self.clock[0] += seconds
        return cancel.is_set()
    def rebuild(self, **cont):
        """Rebuild the proxy with overridden continuous settings, keeping the fake clock and waits.

            Args:
                **cont: continuous config keys overriding CONT.
        """
        self.cfg['continuous'] = {**CONT, **cont}
        self.build()
        self.proxy.wait = self.advancing_wait
        self.proxy.now = lambda: self.clock[0]
    def calls(self):
        """Summarize the requests the fake camera received.

            Returns:
                List of tuples: (op, x, y, space) for ContinuousMove, (op,) otherwise.
        """
        out = []
        for body in self.camera.requests:
            op = p.local(body.tag)
            if op == 'ContinuousMove':
                pt = body.find(f'{{{p.PTZ}}}Velocity/{{{p.TT}}}PanTilt')
                out.append((op, float(pt.get('x')), float(pt.get('y')), pt.get('space')))
            else:
                out.append((op,))
        return out
    def move(self, x, y, extra=''):
        """Send an FOV RelativeMove and wait for the pulse worker to finish.

            Args:
                x: pan FOV offset (number).
                y: tilt FOV offset (number).
                extra: extra XML inside the Translation element.

            Returns:
                The proxy response tuple.
        """
        result = self.call('RelativeMove', fov_move(x, y, extra))
        self.proxy.idle()
        return result
    def test_pulse_sequence_two_axes_and_inversion(self):
        """Verify a two-axis FOV move becomes timed ContinuousMove pulses ended by a Stop, with the inverted tilt axis negated."""
        code, _, reply = self.move(0.25, 0.25)
        self.assertEqual(code, 200)
        self.assertEqual(p.local(p.parse(reply).find(p.q(p.SOAP, 'Body'))[0].tag), 'RelativeMoveResponse')
        g = p.VELOCITY_GENERIC
        # pan: 0.25/0.5 = 0.5 s; tilt (inverted by negative units/s): 0.25/0.25 = 1.0 s
        self.assertEqual(self.calls(), [('ContinuousMove', .5, -.5, g), ('ContinuousMove', 0., -.5, g), ('Stop',)])
        self.assertEqual(self.waits, [.5, .5])
        stop = self.camera.requests[-1]
        self.assertEqual((stop.findtext(p.q(p.PTZ, 'PanTilt')), stop.findtext(p.q(p.PTZ, 'Zoom'))), ('true', 'false'))
    def test_single_axis_negative_and_equal_durations(self):
        """Verify a negative single-axis move sends one ContinuousMove and Stop, and equal axis durations stop together."""
        self.move(-0.25, 0)
        self.assertEqual([c[:3] for c in self.calls()], [('ContinuousMove', -.5, 0.), ('Stop',)][:1] + [('Stop',)])
        self.camera.requests.clear()
        self.move(0.25, 0.125)  # pan .5 s, tilt .5 s: stop together
        self.assertEqual([c[0] for c in self.calls()], ['ContinuousMove', 'Stop'])
    def test_deadband_min_pulse_latency_max_pulse(self):
        """Verify pulses honour the deadband, minimum pulse after latency, and maximum pulse cap."""
        self.cfg['calibration']['pan']['deadband'] = 0.1
        self.build_again = self.rebuild(min_pulse_s=0.3, latency_s=0.1, max_pulse_s=2.0)
        self.move(0.05, 0)    # inside deadband
        self.move(0.1, 0.04)  # pan inside deadband (<=), tilt 0.2 s - 0.1 latency < min pulse
        self.assertEqual(self.camera.requests, [])
        self.assertEqual(self.proxy.moving_until, {})
        self.move(1.0, 0)     # 2.0 s - 0.1 latency
        self.assertEqual(self.waits, [2.0])
        self.waits.clear(); self.rebuild(min_pulse_s=0.3, max_pulse_s=1.0)
        self.move(1.0, 0)     # capped at max_pulse_s
        self.assertEqual(self.waits, [1.0])
        self.waits.clear(); self.rebuild(min_pulse_s=0.3, latency_s=0.1); self.move(0.4, 0)  # 0.8 - 0.1
        self.assertEqual(self.waits, [.9])
    def test_status_moving_during_and_after_pulse(self):
        """Verify GetStatus reports MOVING while a pulse is queued, running and settling, and IDLE afterwards."""
        self.camera.responses['GetStatus'] = (200, response('GetStatus', STATUS))
        def moving():
            """Return the PanTilt MoveStatus text from a GetStatus call.

                    Returns:
                        str such as "IDLE" or "MOVING".
            """
            r = p.parse(self.call('GetStatus', PROFILE)[2])
            return r.find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text
        self.assertEqual(moving(), 'IDLE')
        gate = threading.Event()
        self.proxy.wait = lambda cancel, seconds: (gate.wait(5), self.advancing_wait(cancel, seconds))[1]
        self.call('RelativeMove', fov_move(0.25, 0))
        self.assertEqual(moving(), 'MOVING')       # queued: the worker has not even sent ContinuousMove yet
        gate.set(); self.proxy.idle()               # 0.5 s pulse, Stop confirmed at t=100.5, settle 0.15 s
        self.clock[0] = 100.6
        self.assertEqual(moving(), 'MOVING')
        self.clock[0] = 100.7
        self.assertEqual(moving(), 'IDLE')
    def test_handler_does_not_block_for_pulse(self):
        """Verify RelativeMove returns while the pulse is still waiting and the Stop is sent once the wait ends."""
        gate = threading.Event()
        self.proxy.wait = lambda cancel, seconds: gate.wait(5) and cancel.is_set()
        self.call('RelativeMove', fov_move(0.25, 0))  # returns while the pulse is still waiting
        for _ in range(200):
            if self.camera.requests: break
            time.sleep(0.01)
        self.assertEqual(self.calls()[0][0], 'ContinuousMove')
        gate.set(); self.proxy.idle()
        self.assertEqual([c[0] for c in self.calls()], ['ContinuousMove', 'Stop'])
    def test_new_move_cancels_inflight_pulse(self):
        """Verify a new move cancels the in-flight pulse and replaces it with its own pulse and Stop."""
        self.proxy.wait = lambda cancel, seconds: cancel.wait(10) if seconds > 1 else cancel.is_set()
        self.call('RelativeMove', fov_move(0.75, 0))  # 1.5 s pulse, parked in wait()
        for _ in range(200):
            if self.camera.requests: break
            time.sleep(0.01)
        self.call('RelativeMove', fov_move(0, 0.0625))  # 0.25 s tilt pulse supersedes it
        self.proxy.idle()
        self.assertEqual(self.calls(), [('ContinuousMove', .5, 0., p.VELOCITY_GENERIC), ('ContinuousMove', 0., -.5, p.VELOCITY_GENERIC), ('Stop',)])
    def test_client_stop_cancels_pulse_and_status(self):
        """Verify a client Stop cancels the pending pulse, so only the client Stop is sent, and clears the moving state."""
        self.proxy.wait = lambda cancel, seconds: cancel.wait(10)
        self.call('RelativeMove', fov_move(0.25, 0))
        for _ in range(200):
            if self.camera.requests: break
            time.sleep(0.01)
        self.call('Stop', PROFILE)
        self.proxy.idle()
        self.assertEqual([c[0] for c in self.calls()], ['ContinuousMove', 'Stop'])  # only the client's Stop
        self.assertEqual(self.proxy.moving_until['profile_1'], 0)
    def test_auth_failure_during_pulse_latches(self):
        """Verify a 401 on ContinuousMove latches the proxy with no Stop or retry and blocks later calls."""
        self.camera.responses['ContinuousMove'] = (401, b'Unauthorized')
        self.move(0.25, 0)
        self.assertTrue(self.proxy.blocked)
        self.assertTrue(self.proxy.latch_path.exists())
        self.assertEqual(len(self.camera.requests), 1)  # no Stop or retry after the latch
        with self.assertRaises(p.AuthError): self.call('GetStatus')
        with self.assertRaises(p.AuthError): self.call('RelativeMove', fov_move(0.25, 0))
    def test_upstream_fault_aborts_and_tries_stop(self):
        """Verify a camera fault on ContinuousMove aborts the pulse, tries a Stop without latching, and clears the moving state."""
        fault = p.serialize(p.soap(ET.Element(p.q(p.SOAP, 'Fault'))))
        self.camera.responses['ContinuousMove'] = (500, fault)
        self.move(0.25, 0)
        self.assertFalse(self.proxy.blocked)
        self.assertEqual([c[0] for c in self.calls()], ['ContinuousMove', 'Stop'])
        self.assertEqual(self.proxy.moving_until['profile_1'], 0)
        self.assertEqual(self.waits, [])
    def test_read_only_and_generic_space_still_guarded(self):
        """Verify read-only mode blocks FOV moves and generic-space moves are forwarded untouched when writes are allowed."""
        self.cfg['read_only'] = True
        self.build()
        with self.assertRaises(ValueError): self.call('RelativeMove', fov_move(0.25, 0))
        self.assertEqual(self.camera.requests, [])
        self.cfg['read_only'] = False; self.build()
        self.call('RelativeMove', PROFILE + f'<p:Translation><tt:PanTilt x=".2" y="0" space="{p.GENERIC}"/></p:Translation>')
        self.assertEqual(p.local(self.camera.requests[-1].tag), 'RelativeMove')  # not FOV: untouched passthrough
    def test_velocity_space_learned_and_fov_advertised(self):
        """Verify the camera velocity space URI is learned from options, used in ContinuousMove, and the FOV space is advertised."""
        options = '<p:PTZConfigurationOptions><tt:Spaces><tt:ContinuousPanTiltVelocitySpace><tt:URI>urn:cam-velocity</tt:URI></tt:ContinuousPanTiltVelocitySpace></tt:Spaces></p:PTZConfigurationOptions>'
        self.camera.responses['GetConfigurationOptions'] = (200, response('GetConfigurationOptions', options))
        root = p.parse(self.call('GetConfigurationOptions')[2])
        self.assertEqual([e.text for e in root.findall('.//' + p.q(p.TT, 'RelativePanTiltTranslationSpace') + '/' + p.q(p.TT, 'URI'))], [p.FOV])
        self.move(0.25, 0)
        self.assertEqual(self.calls()[-2][3], 'urn:cam-velocity')
    def test_native_mode_ignores_continuous_block(self):
        """Verify native relative mode sends a single converted RelativeMove and ignores the continuous settings."""
        self.cfg['relative_mode'] = 'native'; self.cfg['calibration']['pan']['k'] = 2.0
        self.build()
        self.call('RelativeMove', fov_move(0.25, 0))
        pt = self.camera.requests[-1].find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt')
        self.assertEqual(pt.attrib, {'x': '0.5', 'y': '0.0', 'space': p.GENERIC})
        self.assertEqual(len(self.camera.requests), 1)

    def test_validation_errors(self):
        """Verify validate_config rejects invalid mode, continuous and zoom-level settings and accepts a native config without a continuous block."""
        good = copy.deepcopy(self.cfg)
        def bad(**changes):
            """Assert that validate_config rejects the good config with the given changes applied.

                    Args:
                        **changes: top-level overrides, or special keys cont (continuous) and levels (zoom levels).
            """
            cfg = copy.deepcopy(good)
            for k, v in changes.items():
                if k == 'cont': cfg['continuous'].update(v)
                elif k == 'levels': cfg['calibration']['zoom_levels'] = v
                else: cfg[k] = v
            with self.assertRaises(ValueError, msg=changes): p.validate_config(cfg)
        p.validate_config(good)
        bad(relative_mode='relative')
        bad(continuous=[1])
        bad(cont={'pan_velocity': 0})
        bad(cont={'tilt_velocity': 1.5})
        bad(cont={'pan_units_per_second': 0})
        bad(cont={'tilt_units_per_second': float('nan')})
        bad(cont={'latency_s': -1})
        bad(cont={'min_pulse_s': 9})
        bad(levels=[{'zoom': 0}, {'zoom': 0}])
        bad(levels=[{'zoom': 'x'}])
        bad(levels=[{'zoom': 0, 'pan': {'k': 1, 'deadband': 2, 'minimum_step': 0}}])
        bad(levels=[{'zoom': 0, 'continuous': {'pan_units_per_second': 0}}])
        bad(levels=[{'zoom': 0, 'continuous': {'bogus': 1}}])
        missing = copy.deepcopy(good); del missing['continuous']['pan_units_per_second']
        with self.assertRaises(ValueError): p.validate_config(missing)
        native = copy.deepcopy(good); native['relative_mode'] = 'native'; del native['continuous']
        p.validate_config(native)  # defaults: native, no continuous block needed

    def test_zoom_override_of_units_per_second(self):
        """Verify a zoom-level continuous override of units per second sets the pulse duration at the interpolated zoom."""
        self.cfg['calibration']['zoom_levels'] = [{'zoom': 0, 'continuous': {'pan_units_per_second': 0.5}}, {'zoom': 1, 'continuous': {'pan_units_per_second': 1.0}}]
        self.build(); self.proxy.wait = self.advancing_wait
        self.proxy.now = lambda: self.clock[0]
        self.proxy.zoom = 0.5   # ups 0.75 -> 0.3 / 0.75 = 0.4 s
        self.move(0.3, 0)
        self.assertAlmostEqual(self.waits[0], .4, places=5)

LEVELS = [{'zoom': 0.0, 'pan': {'k': 1.0, 'deadband': 0.0, 'minimum_step': 0.0, 'table': []}},
          {'zoom': 1.0, 'pan': {'k': 0.5, 'deadband': 0.0, 'minimum_step': 0.0, 'table': []}}]

class ZoomTests(Base):
    """Tests for zoom-level calibration table selection and zoom tracking."""
    def setUp(self):
        """Install two zoom levels in the config and rebuild the proxy."""
        super().setUp()
        self.cfg['calibration']['zoom_levels'] = copy.deepcopy(LEVELS)
        self.build()
    def sent_x(self, x=0.4):
        """Send an FOV pan move and return the pan x value sent to the camera.

            Args:
                x: pan FOV offset (number).

            Returns:
                float x of the last upstream Translation PanTilt.
        """
        self.call('RelativeMove', fov_move(x, 0))
        return float(self.camera.requests[-1].find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt').get('x'))
    def status_zoom(self, z):
        """Feed a camera GetStatus reporting the given zoom through the proxy.

            Args:
                z: zoom position reported by the camera (number).
        """
        inner = f'<p:PTZStatus><tt:Position><tt:PanTilt x="0" y="0"/><tt:Zoom x="{z}"/></tt:Position></p:PTZStatus>'
        self.camera.responses['GetStatus'] = (200, response('GetStatus', inner))
        self.call('GetStatus', PROFILE)
    def test_unknown_zoom_uses_base_tables(self):
        """Verify moves use the base calibration tables when the zoom position is unknown."""
        self.cfg['calibration']['pan']['k'] = 3.0
        self.build()
        self.assertAlmostEqual(self.sent_x(), 1.0)  # 0.4 * 3 clamped, base table
    def test_selection_and_interpolation_from_status(self):
        """Verify the calibration level is selected and interpolated from the zoom reported by GetStatus, clamping to the nearest level beyond range."""
        self.status_zoom(0.0); self.assertAlmostEqual(self.sent_x(), 0.4)
        self.status_zoom(1.0); self.assertAlmostEqual(self.sent_x(), 0.2)
        self.status_zoom(0.5); self.assertAlmostEqual(self.sent_x(), 0.3)   # lerp of translated outputs
        self.status_zoom(0.25); self.assertAlmostEqual(self.sent_x(), 0.35)
        self.status_zoom(7); self.assertAlmostEqual(self.sent_x(), 0.2)     # beyond range: nearest level
    def test_interpolates_outputs_not_tables(self):
        """Verify zoom interpolation blends the translated outputs of neighbouring levels rather than their tables."""
        self.cfg['calibration']['zoom_levels'] = [
            {'zoom': 0, 'pan': {'k': 1, 'deadband': 0, 'minimum_step': 0, 'table': [[-1, -1], [0, 0], [0.5, 0.1], [1, 1]]}},
            {'zoom': 1, 'pan': {'k': 1, 'deadband': 0, 'minimum_step': 0, 'table': [[-1, -0.2], [0, 0], [1, 0.2]]}}]
        self.build(); self.status_zoom(0.5)
        self.assertAlmostEqual(self.sent_x(0.5), (0.1 + 0.1) / 2)
    def test_absolute_zoom_is_tracked_relative_zoom_invalidates(self):
        """Verify an absolute zoom move is tracked, pan-tilt-only moves keep it, and a relative zoom move forgets it."""
        self.call('AbsoluteMove', PROFILE + '<p:Position><tt:Zoom x="1"/></p:Position>')
        self.assertEqual(self.proxy.zoom, 1.0)
        self.assertAlmostEqual(self.sent_x(), 0.2)
        self.call('AbsoluteMove', PROFILE + '<p:Position><tt:PanTilt x="0" y="0"/></p:Position>')
        self.assertEqual(self.proxy.zoom, 1.0)                      # pan/tilt-only move: zoom untouched
        self.call('RelativeMove', fov_move(0, 0, '<tt:Zoom x="-0.5"/>'))
        self.assertIsNone(self.proxy.zoom)                           # outcome unknown: forget, do not guess
        self.assertEqual(self.camera.requests[-1].find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}Zoom').get('x'), '-0.5')  # zoom untouched
    def test_preset_and_continuous_zoom_invalidate_and_next_move_refreshes(self):
        """Verify GotoPreset and continuous zoom invalidate the tracked zoom and the next move refreshes it through GetStatus."""
        self.status_zoom(1.0)
        self.assertEqual(self.proxy.zoom, 1.0)
        self.call('GotoPreset', PROFILE + '<p:PresetToken>1</p:PresetToken>')
        self.assertIsNone(self.proxy.zoom)
        self.status_zoom(0.0)
        self.call('ContinuousMove', PROFILE + '<p:Velocity><tt:Zoom x="0.5"/></p:Velocity>')
        self.assertIsNone(self.proxy.zoom)
        self.status_zoom(1.0)                                         # the camera reports 1.0 when asked
        self.proxy.zoom = None
        self.proxy.moving_until.clear()
        before = len(self.camera.requests)
        self.assertAlmostEqual(self.sent_x(), 0.2)                    # refreshed from GetStatus before translating
        self.assertEqual([p.local(r.tag) for r in self.camera.requests[before:]], ['GetStatus', 'RelativeMove'])
    def test_no_refresh_while_camera_is_moving_or_zoom_unsupported(self):
        """Verify no GetStatus refresh happens while the camera is moving or when it reports no zoom."""
        self.proxy.moving_until['profile_1'] = float('inf')
        before = len(self.camera.requests)
        self.sent_x()
        self.assertEqual([p.local(r.tag) for r in self.camera.requests[before:]], ['RelativeMove'])
        self.proxy.moving_until.clear()
        self.camera.responses['GetStatus'] = (200, response('GetStatus', STATUS))
        self.call('GetStatus', PROFILE)                               # position without a Zoom element
        self.assertFalse(self.proxy.zoom_reported)
        before = len(self.camera.requests)
        self.sent_x()
        self.assertEqual([p.local(r.tag) for r in self.camera.requests[before:]], ['RelativeMove'])
    def test_failed_zoom_move_does_not_update(self):
        """Verify a failed AbsoluteMove zoom leaves the tracked zoom unknown."""
        self.camera.responses['AbsoluteMove'] = (500, p.serialize(p.soap(ET.Element(p.q(p.SOAP, 'Fault')))))
        self.call('AbsoluteMove', PROFILE + '<p:Position><tt:Zoom x="1"/></p:Position>')
        self.assertIsNone(self.proxy.zoom)
    def test_relative_zoom_leaves_zoom_unknown(self):
        """Verify a RelativeMove with a zoom component leaves the tracked zoom unknown."""
        self.call('RelativeMove', fov_move(0, 0, '<tt:Zoom x="0.5"/>'))
        self.assertIsNone(self.proxy.zoom)
    def test_level_without_axis_falls_back_to_base(self):
        """Verify a zoom level without an axis calibration falls back to the base calibration."""
        self.cfg['calibration']['pan']['k'] = 0.1
        self.cfg['calibration']['zoom_levels'] = [{'zoom': 0}, {'zoom': 1}]
        self.build(); self.status_zoom(0.5)
        self.assertAlmostEqual(self.sent_x(), 0.04)




class SignedVelocityTests(unittest.TestCase):
    """calibrate.py marks an inverted axis with a negative velocity; proxy.py must honour it."""

    def make(self, velocity, ups):
        """Build a continuous-mode proxy with the given pan velocity and units per second.

            Args:
                velocity: signed pan velocity (float).
                ups: pan units per second (float).

            Returns:
                A p.Proxy configured for continuous relative mode.
        """
        cfg = json.loads((Path(__file__).parent / 'fixtures' / 'config.json').read_text())
        cfg['read_only'] = False
        cfg['relative_mode'] = 'continuous'
        cfg['continuous'] = {'pan_velocity': velocity, 'tilt_velocity': 0.5,
                             'pan_units_per_second': ups, 'tilt_units_per_second': 1.0}
        return p.Proxy(cfg, 'http://camera/onvif', 'http://proxy/onvif', 'u', 'p', 'pu', 'pp')

    def test_negative_velocity_inverts(self):
        """Verify a negative pan velocity or units per second flips the pulse direction and two negatives cancel."""
        for velocity, ups, expected in ((0.5, 1.0, 1), (-0.5, 1.0, -1), (0.5, -1.0, -1), (-0.5, -1.0, 1)):
            plan = self.make(velocity, ups).plan_pulse([0.5, 0.0])
            self.assertEqual(len(plan), 1)
            self.assertEqual(math.copysign(1, plan[0][1]), expected, (velocity, ups))
            self.assertAlmostEqual(abs(plan[0][1]), 0.5)


if __name__ == '__main__':
    unittest.main()
