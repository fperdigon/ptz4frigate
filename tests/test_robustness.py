"""Proxy robustness (STEP 5): auth detection, XML scope, SOAP versions, pulses, zoom, concurrency."""
import io
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import proxy as p
from tests import test_proxy as tp
from tests.test_proxy import PROFILE, auth_fault, fov_move, request, response


class AuthDetectionTests(tp.Base):
    """Tests for deciding whether a camera reply is an authentication failure that latches the proxy as blocked."""
    def test_preset_named_unauthorized_does_not_latch(self):
        """A preset whose name merely contains auth words is not treated as an auth failure."""
        inner = '<p:Preset token="1"><tt:Name>Unauthorized NotAuthorized</tt:Name></p:Preset>'
        self.camera.responses['GetPresets'] = (200, response('GetPresets', inner))
        self.assertEqual(self.call('GetPresets')[0], 200)
        self.assertFalse(self.proxy.blocked)

    def test_free_text_reason_and_unparseable_error_page_do_not_latch(self):
        """Free-text reasons and unparseable error pages do not latch the blocked state."""
        self.camera.responses['GetStatus'] = (500, b'<html>NotAuthorized<br></html>')
        with self.assertRaises(ET.ParseError):
            self.call('GetStatus')
        self.assertFalse(self.proxy.blocked)

    def test_utf16_not_authorized_fault_latches(self):
        """A UTF-16 encoded NotAuthorized fault latches the blocked state."""
        self.camera.responses['GetStatus'] = (500, auth_fault('utf-16'))
        with self.assertRaises(p.AuthError):
            self.call('GetStatus')
        self.assertTrue(self.proxy.blocked)

    def test_code_must_resolve_to_the_onvif_error_namespace(self):
        """A fault code only counts when its prefix resolves to the ONVIF error namespace."""
        self.camera.responses['GetStatus'] = (500, auth_fault(ter='urn:other'))
        self.call('GetStatus')
        self.assertFalse(self.proxy.blocked)

    def test_soap11_faultcode_and_http_403(self):
        """A SOAP 1.1 faultcode and an HTTP 403 are detected as auth failures, while an unrelated fault is not."""
        fault = ('<s:Envelope xmlns:s="%s" xmlns:ter="%s"><s:Body><s:Fault><faultcode>ter:NotAuthorized</faultcode>'
                 '<faultstring>x</faultstring></s:Fault></s:Body></s:Envelope>' % (p.SOAP11, p.ONVIF_ERR)).encode()
        self.assertTrue(p.auth_failure(500, fault))
        self.assertTrue(p.auth_failure(403, b'forbidden'))
        self.assertFalse(p.auth_failure(500, b'<x/>'))

    def test_wsse_failed_authentication(self):
        """A WS-Security FailedAuthentication fault is detected as an auth failure."""
        fault = auth_fault(code='ter:FailedAuthentication', ter=p.WSSE)
        self.assertTrue(p.auth_failure(500, fault))


class UnauthenticatedClockTests(tp.Base):
    """Tests for the unauthenticated GetSystemDateAndTime exception and its token requirements."""
    def test_get_system_date_and_time_without_token_is_forwarded_unsigned(self):
        """GetSystemDateAndTime without a token is forwarded upstream without a WS-Security header."""
        seen = []
        class Open:
            """Fake opener recording the parsed request and returning a canned GetSystemDateAndTime reply."""
            def open(self, req, timeout=None):
                """Record the parsed request body and return a canned 200 reply.

                Args:
                    req: urllib-style request whose data attribute holds the SOAP bytes.
                    timeout: ignored; accepted for opener compatibility.

                Returns:
                    io.BytesIO reply with code 200 and empty headers.

                Side effects: appends the parsed request root to the enclosing seen list.
                """
                seen.append(p.parse(req.data))
                reply = io.BytesIO(response('GetSystemDateAndTime'))
                reply.code, reply.headers = 200, {}
                return reply
        self.proxy.opener = Open()
        raw = p.serialize(p.soap(ET.fromstring('<d:GetSystemDateAndTime xmlns:d="http://www.onvif.org/ver10/device/wsdl"/>')))
        self.assertEqual(self.proxy.handle(raw, 'application/soap+xml')[0], 200)
        self.assertEqual(len(seen), 1)
        self.assertIsNone(seen[0].find('.//' + p.q(p.WSSE, 'Security')))

    def test_other_operations_need_a_token_and_reach_nothing(self):
        """Any operation other than the clock query needs a token and never reaches the camera without one."""
        raw = p.serialize(p.soap(ET.fromstring(f'<p:GetStatus xmlns:p="{p.PTZ}"/>')))
        with self.assertRaises(p.AuthError):
            self.proxy.handle(raw, 'application/soap+xml')
        self.assertEqual(self.camera.requests, [])

    def test_clock_query_with_a_bad_token_is_rejected(self):
        """A clock query carrying a wrong password is rejected and never reaches the camera."""
        root = p.soap(ET.fromstring('<d:GetSystemDateAndTime xmlns:d="http://www.onvif.org/ver10/device/wsdl"/>'))
        p.sign(root, 'client', 'wrong')
        with self.assertRaises(p.AuthError):
            self.proxy.handle(p.serialize(root), 'application/soap+xml')
        self.assertEqual(self.camera.requests, [])


class XmlTests(tp.Base):
    """Tests for XML parsing and serialisation fidelity and SOAP version handling."""
    RAW = ('<s:Envelope xmlns:s="%s" xmlns:ter="%s" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><s:Body>'
           '<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>ter:InvalidArgVal</s:Value></s:Subcode></s:Code></s:Fault>'
           '<a xsi:type="ter:Thing"/></s:Body></s:Envelope>' % (p.SOAP, p.ONVIF_ERR)).encode()

    def test_declarations_stay_where_they_were_and_never_duplicate(self):
        """Namespace declarations are preserved in place and never duplicated on a round trip."""
        out = p.serialize(p.parse(self.RAW))
        self.assertEqual(out.count(b'xmlns:ter='), 1)
        self.assertEqual(out.count(b'xmlns:s='), 1)
        ET.fromstring(out)  # well-formed
        self.assertEqual(p.serialize(p.parse(out)), out)

    def test_nested_declarations_keep_their_scope(self):
        """Nested redeclarations of a prefix keep their own scope after serialisation."""
        raw = b'<a xmlns:x="u1"><b xmlns:x="u2"><x:c/></b><x:d/></a>'
        out = p.serialize(p.parse(raw))
        root = ET.fromstring(out)
        self.assertEqual(root[0][0].tag, '{u2}c')
        self.assertEqual(root[1].tag, '{u1}d')

    def test_default_namespace_and_attributes(self):
        """Default namespaces, undeclared children and prefixed attributes survive a round trip."""
        raw = b'<a xmlns="u1" xmlns:q="u2" q:k="v&amp;&quot;"><b xmlns=""><c/></b></a>'
        root = ET.fromstring(p.serialize(p.parse(raw)))
        self.assertEqual((root.tag, root[0].tag, root[0][0].tag), ('{u1}a', 'b', 'c'))
        self.assertEqual(root.get('{u2}k'), 'v&"')

    def test_added_elements_declare_what_they_need_once(self):
        """Elements added after parsing declare the namespaces they need once per element."""
        root = p.parse(b'<a xmlns="u1"/>')
        ET.SubElement(root, p.q(p.TT, 'x'))
        ET.SubElement(root, p.q(p.TT, 'y'))
        out = p.serialize(root)
        self.assertEqual(out.count(b'xmlns:tt='), 2)  # one per sibling scope, never duplicated on one element
        ET.fromstring(out)

    def test_soap11_request_gets_soap11_reply_and_content_type(self):
        """A SOAP 1.1 request gets a SOAP 1.1 reply with a text/xml content type."""
        self.cfg.update(relative_mode='continuous', continuous=dict(tp.CONT))
        self.build()
        root = p.soap(ET.fromstring(f'<p:RelativeMove xmlns:p="{p.PTZ}" xmlns:tt="{p.TT}">{fov_move(0.25, 0)}</p:RelativeMove>'), p.SOAP11)
        p.sign(root, 'client', 'client-secret')
        code, ctype, reply = self.proxy.handle(p.serialize(root), 'text/xml')
        self.assertEqual((code, ctype), (200, 'text/xml; charset=utf-8'))
        self.assertEqual(p.parse(reply).tag, p.q(p.SOAP11, 'Envelope'))
        self.proxy.idle()

    def test_upstream_utf16_reply_is_forwarded_as_utf8_with_matching_content_type(self):
        """A UTF-16 upstream reply is forwarded as UTF-8 with a matching content type."""
        body = '<?xml version="1.0" encoding="utf-16"?>' + response('GetStatus').decode().split('?>', 1)[1]
        self.camera.responses['GetStatus'] = (200, body.encode('utf-16'))
        code, ctype, reply = self.call('GetStatus')
        self.assertEqual(ctype, 'application/soap+xml; charset=utf-8')
        reply.decode('utf-8')
        self.assertIn(b"encoding='utf-8'", reply)

    def test_upstream_request_content_type_matches_serialised_bytes(self):
        """The upstream request content type matches the serialised bytes, not the client's declared charset."""
        self.proxy.handle(request('GetStatus', PROFILE), 'application/soap+xml; charset=utf-16; action="x"', 'x')
        seen = self.camera.headers_seen[-1]
        self.assertIn('charset=utf-8', seen['Content-type'])
        self.assertNotIn('utf-16', seen['Content-type'])

    def test_failures_answer_in_the_request_soap_version(self):
        """Failures such as a bad password are answered in the SOAP version of the request."""
        root = p.soap(ET.fromstring(f'<p:GetStatus xmlns:p="{p.PTZ}"/>'), p.SOAP11)
        p.sign(root, 'client', 'bad')
        raw = p.serialize(root)
        conn = _socket(b'POST / HTTP/1.0\r\nContent-Length: ' + str(len(raw)).encode() + b'\r\n\r\n' + raw)
        p.Handler(conn, ('127.0.0.1', 1), SimpleNamespace(proxy=self.proxy))
        out = conn.output.getvalue()
        self.assertIn(b'401', out.split(b'\r\n')[0])
        self.assertIn(b'text/xml; charset=utf-8', out)
        self.assertIn(b'<faultcode>', out)
        self.assertIn(p.SOAP11.encode(), out)


def _socket(raw):
    """Build a fake socket that serves the given bytes and captures what is written.

    Args:
        raw: bytes (HTTP request) the fake socket yields when read.

    Returns:
        Socket instance exposing input, output (BytesIO) and calls (recorded makefile/settimeout events).
    """
    class Socket:
        """Minimal in-memory socket double with input, output and a call log."""
        def __init__(self):
            """Create the in-memory input and output buffers and an empty call log."""
            self.input, self.output, self.calls = io.BytesIO(raw), io.BytesIO(), []
        def makefile(self, *args):
            """Record the call and return the input stream.

            Args:
                *args: ignored makefile arguments (mode, buffering).

            Returns:
                io.BytesIO holding the request bytes.

            Side effects: appends 'makefile' to calls.
            """
            self.calls.append('makefile')
            return self.input
        def sendall(self, data):
            """Write data to the captured output.

            Args:
                data: bytes to append to output.

            Returns:
                None.
            """
            self.output.write(data)
        def shutdown(self, how):
            """Do nothing; present for socket compatibility.

            Args:
                how: ignored shutdown mode.
            """
            pass
        def close(self):
            """Do nothing; present for socket compatibility."""
            pass
        def settimeout(self, value):
            """Record the timeout that was requested.

            Args:
                value: timeout in seconds.

            Side effects: appends ('settimeout', value) to calls.
            """
            self.calls.append(('settimeout', value))
    return Socket()


class ZeroMoveTests(tp.Base):
    """Tests that zero or negligible moves are dropped while real moves are forwarded unchanged."""
    def zero(self, x, y, space=p.FOV, extra=''):
        """Send a relative pan/tilt move through the proxy and return its reply.

        Args:
            x: pan translation value.
            y: tilt translation value.
            space: coordinate space URI for the translation (defaults to FOV).
            extra: additional XML appended inside the Translation element (e.g. a Zoom).

        Returns:
            (code, content type, body bytes) tuple from the proxy.
        """
        inner = PROFILE + f'<p:Translation><tt:PanTilt x="{x}" y="{y}" space="{space}"/>{extra}</p:Translation>'
        return self.call('RelativeMove', inner)

    def status(self):
        """Query the emulated move status and return the PanTilt state text.

        Returns:
            str such as 'IDLE' or 'MOVING' for the profile's pan/tilt.

        Side effects: sets a canned GetStatus response and enables move-status emulation.
        """
        self.camera.responses['GetStatus'] = (200, response('GetStatus', tp.STATUS))
        self.cfg['move_status']['emulate'] = True
        r = p.parse(self.call('GetStatus', PROFILE)[2])
        return r.find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text

    def test_all_zero_relative_move_is_not_forwarded(self):
        """All-zero or negligible relative moves are answered locally and nothing is sent to the camera."""
        self.cfg['move_status']['emulate'] = True
        self.build()
        for args in ((0, 0), (0.0, 1e-9), (-1e-8, 0), (0, 0, p.GENERIC)):
            code, ctype, reply = self.zero(*args)
            self.assertEqual(code, 200)
            self.assertEqual(p.local(p.parse(reply).find(p.q(p.SOAP, 'Body'))[0].tag), 'RelativeMoveResponse')
        self.assertEqual(self.camera.requests, [])
        self.assertEqual(self.status(), 'IDLE')

    def test_zoom_in_the_same_move_is_still_forwarded(self):
        """A zoom component in an otherwise zero move is still forwarded."""
        self.zero(0, 0, extra='<tt:Zoom x="0.1"/>')
        self.assertEqual([p.local(r.tag) for r in self.camera.requests], ['RelativeMove'])

    def test_zero_axis_is_exactly_zero_and_not_lifted_to_minimum_step(self):
        """An axis requested as zero stays exactly zero and is not raised to the minimum step."""
        self.cfg['calibration']['tilt']['minimum_step'] = 0.05
        self.cfg['calibration']['tilt']['k'] = 1.0
        self.build()
        self.zero(0.3, 1e-9)
        pt = self.camera.requests[-1].find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt')
        self.assertEqual(float(pt.get('y')), 0.0)
        self.assertNotEqual(float(pt.get('x')), 0.0)

    def test_move_inside_deadband_on_both_axes_is_not_forwarded(self):
        """A move inside the deadband on both axes is not forwarded."""
        self.cfg['calibration']['pan']['deadband'] = 0.2
        self.cfg['calibration']['tilt']['deadband'] = 0.2
        self.build()
        self.zero(0.1, -0.1)
        self.assertEqual(self.camera.requests, [])


class SpeedAndSequentialTimingTests(tp.Base):
    """Tests for speed stripping and the emulated duration of sequential versus simultaneous axes."""
    SPEED = '<p:Speed><tt:PanTilt x="1" y="1"/></p:Speed>'

    def move(self, x, y):
        """Send a relative FOV move that includes a Speed element.

        Args:
            x: pan translation value.
            y: tilt translation value.

        Returns:
            (code, content type, body bytes) tuple from the proxy.
        """
        inner = PROFILE + f'<p:Translation><tt:PanTilt x="{x}" y="{y}" space="{p.FOV}"/></p:Translation>' + self.SPEED
        return self.call('RelativeMove', inner)

    def forwarded_speed(self):
        """Return the Speed element of the last request the camera saw.

        Returns:
            xml Element, or None when the forwarded request has no Speed.
        """
        return self.camera.requests[-1].find(p.q(p.PTZ, 'Speed'))

    def test_speed_is_passed_through_by_default(self):
        """Speed is passed through to the camera by default."""
        self.move(0.5, 0.5)
        self.assertIsNotNone(self.forwarded_speed())

    def test_strip_speed_removes_speed_from_forwarded_move(self):
        """With strip_speed enabled the forwarded RelativeMove carries no Speed."""
        self.cfg['strip_speed'] = True
        self.build()
        self.move(0.5, 0.5)
        self.assertEqual(p.local(self.camera.requests[-1].tag), 'RelativeMove')
        self.assertIsNone(self.forwarded_speed())

    def test_strip_speed_rejects_non_boolean(self):
        """A non-boolean strip_speed value is rejected when the proxy is built."""
        self.cfg['strip_speed'] = 'yes'
        with self.assertRaises(ValueError):
            self.build()

    def emulated_seconds(self, sequential):
        """Send a move under the emulation timing config and report the emulated duration.

        Args:
            sequential: bool, whether pan and tilt run one after the other.

        Returns:
            (seconds, x, y) with the emulated move duration from a fixed clock of 100.0 and the absolute forwarded pan and tilt values.

        Side effects: rebuilds the proxy and replaces its clock.
        """
        ms = self.cfg['move_status']
        ms.update(emulate=True, base_seconds=2.0, sequential_axes=sequential)
        ms.pop('pan_seconds_per_unit', None); ms.pop('tilt_seconds_per_unit', None)
        ms.update(pan_seconds_per_generic_unit=1.0, tilt_seconds_per_generic_unit=1.0)
        self.build()
        self.proxy.now = lambda: 100.0
        self.move(0.5, 0.5)
        pt = self.camera.requests[-1].find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt')
        x, y = abs(float(pt.get('x'))), abs(float(pt.get('y')))
        return max(self.proxy.moving_until.values()) - 100.0, x, y

    def test_simultaneous_axes_use_the_longer_axis(self):
        """Simultaneous axes take the base time plus the longer axis."""
        seconds, x, y = self.emulated_seconds(False)
        self.assertAlmostEqual(seconds, 2.0 + max(x, y))

    def test_sequential_axes_add_up(self):
        """Sequential axes take the base time plus both axes."""
        seconds, x, y = self.emulated_seconds(True)
        self.assertGreater(x, 0); self.assertGreater(y, 0)
        self.assertAlmostEqual(seconds, 2.0 + x + y)

class PulseHarness(tp.Base):
    """Base class that runs the proxy in continuous pulse mode with a controllable clock and wait."""
    def setUp(self):
        """Configure continuous relative mode with emulation and install a fake clock and wait."""
        super().setUp()
        self.cfg.update(relative_mode='continuous', continuous=dict(tp.CONT))
        self.cfg['move_status']['emulate'] = True
        self.build()
        self.waits, self.clock = [], [100.]
        self.proxy.now = lambda: self.clock[0]
        self.proxy.wait = self.advance

    def advance(self, cancel, seconds):
        """Fake wait that records the duration and advances the fake clock.

        Args:
            cancel: threading.Event that aborts the wait when set.
            seconds: requested wait in seconds.

        Returns:
            bool, True if cancel is set.

        Side effects: appends to waits and advances clock unless cancelled.
        """
        self.waits.append(round(seconds, 6))
        if not cancel.is_set():
            self.clock[0] += max(0., seconds)
        return cancel.is_set()

    def ops(self):
        """List the operation names of the requests the camera received.

        Returns:
            list of local operation name strings in arrival order.
        """
        return [p.local(r.tag) for r in self.camera.requests]

    def status(self):
        """Query the emulated move status and return the PanTilt state text.

        Returns:
            str such as 'IDLE' or 'MOVING'.

        Side effects: sets a canned GetStatus response on the fake camera.
        """
        self.camera.responses['GetStatus'] = (200, response('GetStatus', tp.STATUS))
        r = p.parse(self.call('GetStatus', PROFILE)[2])
        return r.find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text

    def hold(self):
        """Park the next pulse worker inside wait() until released."""
        release = threading.Event()
        self.proxy.wait = lambda cancel, seconds: (cancel.wait(5) if not release.is_set() else None, self.advance(cancel, seconds))[1] if not release.is_set() else self.advance(cancel, seconds)
        return release

    def wait_for(self, predicate):
        """Poll until a condition holds or fail after about three seconds.

        Args:
            predicate: zero-argument callable returning truthy when satisfied.

        Raises:
            AssertionError: via self.fail when the condition never holds.
        """
        for _ in range(300):
            if predicate():
                return
            time.sleep(0.01)
        self.fail('timed out')


class PulseTests(PulseHarness):
    """Tests for the continuous-move pulse lifecycle, replacement, stop handling and timing."""
    def test_continuous_move_carries_a_bounded_camera_timeout(self):
        """A pulse's ContinuousMove carries a bounded camera timeout of pulse length plus grace."""
        self.call('RelativeMove', fov_move(0.25, 0)); self.proxy.idle()
        timeout = self.camera.requests[0].findtext(p.q(p.PTZ, 'Timeout'))
        self.assertEqual(timeout, 'PT2.50S')  # 0.5 s pulse + 2 s grace

    def test_failed_final_stop_keeps_moving_and_recovers_with_bounded_retries(self):
        """A failed final Stop keeps the status MOVING and is retried a bounded number of times until delivered."""
        stops = []
        real = self.proxy.upstream
        def flaky(root, action=None, signed=True, deadline=None):
            """Fail the first two Stop calls with OSError and delegate everything else.

            Args:
                root: SOAP request element.
                action: SOAP action string, if any.
                signed: whether to sign the request.
                deadline: optional absolute deadline.

            Returns:
                Whatever the real upstream call returns.

            Raises:
                OSError: for the first two Stop calls.
            """
            if 'Stop' in (action or '') and len(stops) < 2:
                stops.append(1)
                raise OSError('lost')
            return real(root, action, signed, deadline)
        self.proxy.upstream = flaky
        self.call('RelativeMove', fov_move(0.25, 0)); self.proxy.idle()
        self.assertEqual(len(stops), 2)
        self.assertEqual(self.ops(), ['ContinuousMove', 'Stop'])  # third attempt delivered
        self.assertEqual(self.status(), 'MOVING')                  # settle starts after the Stop, 0.15 s
        self.clock[0] += 1
        self.assertEqual(self.status(), 'IDLE')

    def test_stop_that_never_gets_through_stays_moving_until_camera_timeout_then_idles(self):
        """A Stop that never gets through leaves the status MOVING until the camera timeout passes, then IDLE."""
        def dead(root, action=None, signed=True, deadline=None):
            """Fail every Stop call with OSError and delegate everything else.

            Args:
                root: SOAP request element.
                action: SOAP action string, if any.
                signed: whether to sign the request.
                deadline: optional absolute deadline.

            Returns:
                Whatever the real upstream call returns.

            Raises:
                OSError: for every Stop call.
            """
            if 'Stop' in (action or ''):
                raise OSError('lost')
            return real(root, action, signed, deadline)
        real = self.proxy.upstream
        self.proxy.upstream = dead
        self.call('RelativeMove', fov_move(0.25, 0)); self.proxy.idle()
        self.assertEqual(self.status(), 'MOVING')
        self.clock[0] += 2.5 + 0.5          # camera Timeout (0.5 + 2) + settle has passed
        self.assertEqual(self.status(), 'IDLE')

    def test_completed_pulses_are_released(self):
        """Completed pulses and their workers are released from the proxy's bookkeeping."""
        for _ in range(5):
            self.call('RelativeMove', fov_move(0.25, 0)); self.proxy.idle()
        self.assertEqual(self.proxy.pulses, {})
        self.assertEqual(self.proxy.workers, set())

    def test_replacement_keeps_old_pulse_responsible_until_it_succeeds(self):
        """A rejected replacement move leaves the old pulse responsible until a replacement succeeds."""
        release = self.hold()
        self.call('RelativeMove', fov_move(0.75, 0))
        self.wait_for(lambda: self.ops() == ['ContinuousMove'])
        old = self.proxy.pulses['profile_1']
        self.camera.responses['ContinuousMove'] = (500, p.serialize(p.soap(ET.Element(p.q(p.SOAP, 'Fault')))))
        self.call('RelativeMove', fov_move(0, 0.0625))             # camera rejects the replacement
        self.wait_for(lambda: self.proxy.pulses.get('profile_1') is old)
        self.assertFalse(old.cancel.is_set())                      # the old pulse still owns the camera
        self.camera.responses.pop('ContinuousMove')
        release.set(); self.proxy.idle()
        self.assertEqual(self.ops(), ['ContinuousMove', 'ContinuousMove', 'Stop'])

    def test_superseded_worker_cannot_touch_newer_state(self):
        """A superseded worker cannot overwrite newer state or send its own Stop."""
        release = self.hold()
        self.call('RelativeMove', fov_move(0.75, 0))
        self.wait_for(lambda: self.ops() == ['ContinuousMove'])
        old = self.proxy.pulses['profile_1']
        self.proxy.wait = self.advance
        self.call('RelativeMove', fov_move(0, 0.0625))
        self.wait_for(lambda: old.cancel.is_set() and self.proxy.pulses.get('profile_1') is None)
        settled = self.proxy.moving_until['profile_1']
        release.set(); self.proxy.idle()
        self.assertEqual(self.proxy.moving_until['profile_1'], settled)
        self.assertEqual(self.ops(), ['ContinuousMove', 'ContinuousMove', 'Stop'])  # old sent no Stop

    def test_empty_plan_replaces_a_running_pulse_with_stop(self):
        """An empty plan replaces a running pulse with a Stop."""
        release = self.hold()
        self.call('RelativeMove', fov_move(0.75, 0))
        self.wait_for(lambda: self.ops() == ['ContinuousMove'])
        old = self.proxy.pulses['profile_1']
        self.call('RelativeMove', fov_move(0.0, 0.0))              # nothing worth moving
        self.assertTrue(old.cancel.is_set())
        release.set(); self.proxy.idle()
        self.assertEqual(self.ops(), ['ContinuousMove', 'Stop'])

    def test_empty_plan_with_nothing_running_sends_nothing(self):
        """An empty plan with no pulse running sends nothing and reports IDLE."""
        self.call('RelativeMove', fov_move(0.0, 0.0))
        self.assertEqual(self.camera.requests, [])
        self.assertEqual(self.status(), 'IDLE')

    def test_generic_relative_move_replaces_pulse_only_when_accepted(self):
        """A generic-space relative move cancels the running pulse only once the camera accepts it."""
        release = self.hold()
        self.call('RelativeMove', fov_move(0.75, 0))
        self.wait_for(lambda: self.ops() == ['ContinuousMove'])
        old = self.proxy.pulses['profile_1']
        generic = PROFILE + f'<p:Translation><tt:PanTilt x=".1" y="0" space="{p.GENERIC}"/></p:Translation>'
        self.camera.responses['RelativeMove'] = (500, p.serialize(p.soap(ET.Element(p.q(p.SOAP, 'Fault')))))
        self.call('RelativeMove', generic)
        self.assertFalse(old.cancel.is_set())
        self.camera.responses.pop('RelativeMove')
        self.call('RelativeMove', generic)
        self.assertTrue(old.cancel.is_set())
        release.set(); self.proxy.idle()

    def test_zoom_only_commands_do_not_cancel_a_pan_tilt_pulse(self):
        """Zoom-only commands and zoom-only stops leave a pan/tilt pulse running, while a pan/tilt stop cancels it."""
        release = self.hold()
        self.call('RelativeMove', fov_move(0.75, 0))
        self.wait_for(lambda: self.ops() == ['ContinuousMove'])
        old = self.proxy.pulses['profile_1']
        self.call('RelativeMove', PROFILE + '<p:Translation><tt:Zoom x="0.1"/></p:Translation>')
        self.call('ContinuousMove', PROFILE + '<p:Velocity><tt:Zoom x="0.1"/></p:Velocity>')
        self.assertFalse(old.cancel.is_set())
        self.call('Stop', PROFILE + '<p:PanTilt>false</p:PanTilt><p:Zoom>true</p:Zoom>')
        self.assertFalse(old.cancel.is_set())
        self.call('Stop', PROFILE + '<p:PanTilt>true</p:PanTilt>')
        self.assertTrue(old.cancel.is_set())
        release.set(); self.proxy.idle()

    def test_rejected_client_stop_leaves_the_pulse_responsible(self):
        """A client Stop the camera rejects leaves the pulse responsible, and it later sends its own Stop."""
        release = self.hold()
        self.call('RelativeMove', fov_move(0.75, 0))
        self.wait_for(lambda: self.ops() == ['ContinuousMove'])
        old = self.proxy.pulses['profile_1']
        self.camera.responses['Stop'] = (500, p.serialize(p.soap(ET.Element(p.q(p.SOAP, 'Fault')))))
        self.call('Stop', PROFILE)
        self.assertFalse(old.cancel.is_set())
        self.camera.responses.pop('Stop')
        release.set(); self.proxy.idle()
        self.assertEqual(self.ops()[-1], 'Stop')

    def test_monotonic_deadlines_do_not_drift_with_slow_calls(self):
        """Pulse deadlines are monotonic, so slow upstream calls shorten later waits instead of drifting."""
        real_call = self.proxy.pulse_call
        def slow(pulse, profile, body, urgent=False):
            """Run the real pulse call, then advance the fake clock by 0.1 s.

            Args:
                pulse: pulse object being driven.
                profile: profile token string.
                body: request body element.
                urgent: bool, whether the call is a priority stop.

            Returns:
                The real pulse_call result.

            Side effects: advances the fake clock.
            """
            ok = real_call(pulse, profile, body, urgent)
            self.clock[0] += 0.1                                   # every upstream call costs 0.1 s
            return ok
        self.proxy.pulse_call = slow
        self.call('RelativeMove', fov_move(0.25, 0.125)); self.proxy.idle()   # pan 0.5 s, tilt 0.5 s, same stop
        self.assertAlmostEqual(self.waits[0], 0.5, places=5)
        self.call('RelativeMove', fov_move(0.25, 0.25)); self.proxy.idle()    # pan 0.5 s then tilt 1.0 s
        # the second wait is shortened by the time the first call and wait already used
        self.assertLess(self.waits[-1], 0.5)


class StopPriorityTests(unittest.TestCase):
    """Tests for the priority gate that serves waiting stops before normal calls."""
    def test_waiting_stop_goes_before_waiting_normal_calls(self):
        """A waiting stop is admitted before earlier waiting normal calls."""
        gate = p.Gate()
        order = []
        def worker(name, urgent, delay):
            """Wait, take the gate and record the name in order.

            Args:
                name: label appended to order once the gate is held.
                urgent: bool, whether to queue as a priority call.
                delay: seconds to sleep before requesting the gate.

            Side effects: appends name to the enclosing order list.
            """
            time.sleep(delay)
            with gate.hold(urgent, 5):
                order.append(name)
        with gate.hold(False, 1):
            threads = [threading.Thread(target=worker, args=('normal-a', False, 0.0)),
                       threading.Thread(target=worker, args=('normal-b', False, 0.05)),
                       threading.Thread(target=worker, args=('stop', True, 0.15))]
            for t in threads: t.start()
            time.sleep(0.4)
        for t in threads: t.join(5)
        self.assertEqual(order[0], 'stop')
        self.assertEqual(sorted(order[1:]), ['normal-a', 'normal-b'])

    def test_gate_times_out_instead_of_waiting_forever(self):
        """A gate waiter gives up with Busy after its timeout instead of waiting forever."""
        gate = p.Gate()
        with gate.hold(False, 1):
            with self.assertRaises(p.Busy):
                with gate.hold(False, 0.05):
                    pass


class ConcurrencyTests(tp.Base):
    """Tests for socket timeouts, connection caps, body deadlines and upstream busy handling."""
    def test_socket_timeout_is_set_before_the_request_is_parsed(self):
        """The socket timeout is applied before the request stream is created and parsed."""
        raw = request('GetNodes')
        conn = _socket(b'POST / HTTP/1.0\r\nContent-Length: ' + str(len(raw)).encode() + b'\r\n\r\n' + raw)
        p.Handler(conn, ('127.0.0.1', 1), SimpleNamespace(proxy=self.proxy))
        self.assertEqual(conn.calls[0], ('settimeout', 15))
        self.assertEqual(conn.calls[1], 'makefile')

    def test_connection_cap_answers_503_without_a_worker(self):
        """When all connection slots are taken the server answers 503 without starting a worker."""
        server = p.BoundedServer(('127.0.0.1', 0), p.Handler, max_clients=1)
        try:
            self.assertTrue(server.slots.acquire(blocking=False))
            conn = _socket(b'')
            server.process_request(conn, ('127.0.0.1', 1))
            self.assertIn(b'503', conn.output.getvalue())
        finally:
            server.server_close()

    def test_slow_body_hits_the_total_deadline(self):
        """A body that trickles in too slowly fails against the total read deadline."""
        class Slow(io.BytesIO):
            """Body stream double whose reads are slow and return one byte each."""
            def read(self, n=-1):
                """Sleep briefly and return a single byte.

                Args:
                    n: ignored requested size.

                Returns:
                    b'x'.
                """
                time.sleep(0.02)
                return b'x'
        handler = p.Handler.__new__(p.Handler)
        handler.rfile = Slow()
        with self.assertRaises(ValueError):
            handler.read_body(1000, time.monotonic() + 0.1)

    def test_busy_upstream_times_out_with_504_not_a_hang(self):
        """A busy upstream gate yields Busy within the request budget rather than a hang."""
        self.proxy.gate = p.Gate()
        original = p.REQUEST_BUDGET_S
        p.REQUEST_BUDGET_S = 0.1
        try:
            with self.proxy.gate.hold(False, 1):
                with self.assertRaises(p.Busy):
                    self.call('GetNodes')
        finally:
            p.REQUEST_BUDGET_S = original


if __name__ == '__main__':
    unittest.main()
