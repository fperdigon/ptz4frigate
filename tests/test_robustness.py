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
    def test_preset_named_unauthorized_does_not_latch(self):
        inner = '<p:Preset token="1"><tt:Name>Unauthorized NotAuthorized</tt:Name></p:Preset>'
        self.camera.responses['GetPresets'] = (200, response('GetPresets', inner))
        self.assertEqual(self.call('GetPresets')[0], 200)
        self.assertFalse(self.proxy.blocked)

    def test_free_text_reason_and_unparseable_error_page_do_not_latch(self):
        self.camera.responses['GetStatus'] = (500, b'<html>NotAuthorized<br></html>')
        with self.assertRaises(ET.ParseError):
            self.call('GetStatus')
        self.assertFalse(self.proxy.blocked)

    def test_utf16_not_authorized_fault_latches(self):
        self.camera.responses['GetStatus'] = (500, auth_fault('utf-16'))
        with self.assertRaises(p.AuthError):
            self.call('GetStatus')
        self.assertTrue(self.proxy.blocked)

    def test_code_must_resolve_to_the_onvif_error_namespace(self):
        self.camera.responses['GetStatus'] = (500, auth_fault(ter='urn:other'))
        self.call('GetStatus')
        self.assertFalse(self.proxy.blocked)

    def test_soap11_faultcode_and_http_403(self):
        fault = ('<s:Envelope xmlns:s="%s" xmlns:ter="%s"><s:Body><s:Fault><faultcode>ter:NotAuthorized</faultcode>'
                 '<faultstring>x</faultstring></s:Fault></s:Body></s:Envelope>' % (p.SOAP11, p.ONVIF_ERR)).encode()
        self.assertTrue(p.auth_failure(500, fault))
        self.assertTrue(p.auth_failure(403, b'forbidden'))
        self.assertFalse(p.auth_failure(500, b'<x/>'))

    def test_wsse_failed_authentication(self):
        fault = auth_fault(code='ter:FailedAuthentication', ter=p.WSSE)
        self.assertTrue(p.auth_failure(500, fault))


class UnauthenticatedClockTests(tp.Base):
    def test_get_system_date_and_time_without_token_is_forwarded_unsigned(self):
        seen = []
        class Open:
            def open(self, req, timeout=None):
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
        raw = p.serialize(p.soap(ET.fromstring(f'<p:GetStatus xmlns:p="{p.PTZ}"/>')))
        with self.assertRaises(p.AuthError):
            self.proxy.handle(raw, 'application/soap+xml')
        self.assertEqual(self.camera.requests, [])

    def test_clock_query_with_a_bad_token_is_rejected(self):
        root = p.soap(ET.fromstring('<d:GetSystemDateAndTime xmlns:d="http://www.onvif.org/ver10/device/wsdl"/>'))
        p.sign(root, 'client', 'wrong')
        with self.assertRaises(p.AuthError):
            self.proxy.handle(p.serialize(root), 'application/soap+xml')
        self.assertEqual(self.camera.requests, [])


class XmlTests(tp.Base):
    RAW = ('<s:Envelope xmlns:s="%s" xmlns:ter="%s" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><s:Body>'
           '<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>ter:InvalidArgVal</s:Value></s:Subcode></s:Code></s:Fault>'
           '<a xsi:type="ter:Thing"/></s:Body></s:Envelope>' % (p.SOAP, p.ONVIF_ERR)).encode()

    def test_declarations_stay_where_they_were_and_never_duplicate(self):
        out = p.serialize(p.parse(self.RAW))
        self.assertEqual(out.count(b'xmlns:ter='), 1)
        self.assertEqual(out.count(b'xmlns:s='), 1)
        ET.fromstring(out)  # well-formed
        self.assertEqual(p.serialize(p.parse(out)), out)

    def test_nested_declarations_keep_their_scope(self):
        raw = b'<a xmlns:x="u1"><b xmlns:x="u2"><x:c/></b><x:d/></a>'
        out = p.serialize(p.parse(raw))
        root = ET.fromstring(out)
        self.assertEqual(root[0][0].tag, '{u2}c')
        self.assertEqual(root[1].tag, '{u1}d')

    def test_default_namespace_and_attributes(self):
        raw = b'<a xmlns="u1" xmlns:q="u2" q:k="v&amp;&quot;"><b xmlns=""><c/></b></a>'
        root = ET.fromstring(p.serialize(p.parse(raw)))
        self.assertEqual((root.tag, root[0].tag, root[0][0].tag), ('{u1}a', 'b', 'c'))
        self.assertEqual(root.get('{u2}k'), 'v&"')

    def test_added_elements_declare_what_they_need_once(self):
        root = p.parse(b'<a xmlns="u1"/>')
        ET.SubElement(root, p.q(p.TT, 'x'))
        ET.SubElement(root, p.q(p.TT, 'y'))
        out = p.serialize(root)
        self.assertEqual(out.count(b'xmlns:tt='), 2)  # one per sibling scope, never duplicated on one element
        ET.fromstring(out)

    def test_soap11_request_gets_soap11_reply_and_content_type(self):
        self.cfg.update(relative_mode='continuous', continuous=dict(tp.CONT))
        self.build()
        root = p.soap(ET.fromstring(f'<p:RelativeMove xmlns:p="{p.PTZ}" xmlns:tt="{p.TT}">{fov_move(0.25, 0)}</p:RelativeMove>'), p.SOAP11)
        p.sign(root, 'client', 'client-secret')
        code, ctype, reply = self.proxy.handle(p.serialize(root), 'text/xml')
        self.assertEqual((code, ctype), (200, 'text/xml; charset=utf-8'))
        self.assertEqual(p.parse(reply).tag, p.q(p.SOAP11, 'Envelope'))
        self.proxy.idle()

    def test_upstream_utf16_reply_is_forwarded_as_utf8_with_matching_content_type(self):
        body = '<?xml version="1.0" encoding="utf-16"?>' + response('GetStatus').decode().split('?>', 1)[1]
        self.camera.responses['GetStatus'] = (200, body.encode('utf-16'))
        code, ctype, reply = self.call('GetStatus')
        self.assertEqual(ctype, 'application/soap+xml; charset=utf-8')
        reply.decode('utf-8')
        self.assertIn(b"encoding='utf-8'", reply)

    def test_upstream_request_content_type_matches_serialised_bytes(self):
        self.proxy.handle(request('GetStatus', PROFILE), 'application/soap+xml; charset=utf-16; action="x"', 'x')
        seen = self.camera.headers_seen[-1]
        self.assertIn('charset=utf-8', seen['Content-type'])
        self.assertNotIn('utf-16', seen['Content-type'])

    def test_failures_answer_in_the_request_soap_version(self):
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
    class Socket:
        def __init__(self):
            self.input, self.output, self.calls = io.BytesIO(raw), io.BytesIO(), []
        def makefile(self, *args):
            self.calls.append('makefile')
            return self.input
        def sendall(self, data): self.output.write(data)
        def shutdown(self, how): pass
        def close(self): pass
        def settimeout(self, value): self.calls.append(('settimeout', value))
    return Socket()


class ZeroMoveTests(tp.Base):
    def zero(self, x, y, space=p.FOV, extra=''):
        inner = PROFILE + f'<p:Translation><tt:PanTilt x="{x}" y="{y}" space="{space}"/>{extra}</p:Translation>'
        return self.call('RelativeMove', inner)

    def status(self):
        self.camera.responses['GetStatus'] = (200, response('GetStatus', tp.STATUS))
        self.cfg['move_status']['emulate'] = True
        r = p.parse(self.call('GetStatus', PROFILE)[2])
        return r.find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text

    def test_all_zero_relative_move_is_not_forwarded(self):
        self.cfg['move_status']['emulate'] = True
        self.build()
        for args in ((0, 0), (0.0, 1e-9), (-1e-8, 0), (0, 0, p.GENERIC)):
            code, ctype, reply = self.zero(*args)
            self.assertEqual(code, 200)
            self.assertEqual(p.local(p.parse(reply).find(p.q(p.SOAP, 'Body'))[0].tag), 'RelativeMoveResponse')
        self.assertEqual(self.camera.requests, [])
        self.assertEqual(self.status(), 'IDLE')

    def test_zoom_in_the_same_move_is_still_forwarded(self):
        self.zero(0, 0, extra='<tt:Zoom x="0.1"/>')
        self.assertEqual([p.local(r.tag) for r in self.camera.requests], ['RelativeMove'])

    def test_zero_axis_is_exactly_zero_and_not_lifted_to_minimum_step(self):
        self.cfg['calibration']['tilt']['minimum_step'] = 0.05
        self.cfg['calibration']['tilt']['k'] = 1.0
        self.build()
        self.zero(0.3, 1e-9)
        pt = self.camera.requests[-1].find(f'{{{p.PTZ}}}Translation/{{{p.TT}}}PanTilt')
        self.assertEqual(float(pt.get('y')), 0.0)
        self.assertNotEqual(float(pt.get('x')), 0.0)

    def test_move_inside_deadband_on_both_axes_is_not_forwarded(self):
        self.cfg['calibration']['pan']['deadband'] = 0.2
        self.cfg['calibration']['tilt']['deadband'] = 0.2
        self.build()
        self.zero(0.1, -0.1)
        self.assertEqual(self.camera.requests, [])


class SpeedAndSequentialTimingTests(tp.Base):
    SPEED = '<p:Speed><tt:PanTilt x="1" y="1"/></p:Speed>'

    def move(self, x, y):
        inner = PROFILE + f'<p:Translation><tt:PanTilt x="{x}" y="{y}" space="{p.FOV}"/></p:Translation>' + self.SPEED
        return self.call('RelativeMove', inner)

    def forwarded_speed(self):
        return self.camera.requests[-1].find(p.q(p.PTZ, 'Speed'))

    def test_speed_is_passed_through_by_default(self):
        self.move(0.5, 0.5)
        self.assertIsNotNone(self.forwarded_speed())

    def test_strip_speed_removes_speed_from_forwarded_move(self):
        self.cfg['strip_speed'] = True
        self.build()
        self.move(0.5, 0.5)
        self.assertEqual(p.local(self.camera.requests[-1].tag), 'RelativeMove')
        self.assertIsNone(self.forwarded_speed())

    def test_strip_speed_rejects_non_boolean(self):
        self.cfg['strip_speed'] = 'yes'
        with self.assertRaises(ValueError):
            self.build()

    def emulated_seconds(self, sequential):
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
        seconds, x, y = self.emulated_seconds(False)
        self.assertAlmostEqual(seconds, 2.0 + max(x, y))

    def test_sequential_axes_add_up(self):
        seconds, x, y = self.emulated_seconds(True)
        self.assertGreater(x, 0); self.assertGreater(y, 0)
        self.assertAlmostEqual(seconds, 2.0 + x + y)

class PulseHarness(tp.Base):
    def setUp(self):
        super().setUp()
        self.cfg.update(relative_mode='continuous', continuous=dict(tp.CONT))
        self.cfg['move_status']['emulate'] = True
        self.build()
        self.waits, self.clock = [], [100.]
        self.proxy.now = lambda: self.clock[0]
        self.proxy.wait = self.advance

    def advance(self, cancel, seconds):
        self.waits.append(round(seconds, 6))
        if not cancel.is_set():
            self.clock[0] += max(0., seconds)
        return cancel.is_set()

    def ops(self):
        return [p.local(r.tag) for r in self.camera.requests]

    def status(self):
        self.camera.responses['GetStatus'] = (200, response('GetStatus', tp.STATUS))
        r = p.parse(self.call('GetStatus', PROFILE)[2])
        return r.find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt')).text

    def hold(self):
        """Park the next pulse worker inside wait() until released."""
        release = threading.Event()
        self.proxy.wait = lambda cancel, seconds: (cancel.wait(5) if not release.is_set() else None, self.advance(cancel, seconds))[1] if not release.is_set() else self.advance(cancel, seconds)
        return release

    def wait_for(self, predicate):
        for _ in range(300):
            if predicate():
                return
            time.sleep(0.01)
        self.fail('timed out')


class PulseTests(PulseHarness):
    def test_continuous_move_carries_a_bounded_camera_timeout(self):
        self.call('RelativeMove', fov_move(0.25, 0)); self.proxy.idle()
        timeout = self.camera.requests[0].findtext(p.q(p.PTZ, 'Timeout'))
        self.assertEqual(timeout, 'PT2.50S')  # 0.5 s pulse + 2 s grace

    def test_failed_final_stop_keeps_moving_and_recovers_with_bounded_retries(self):
        stops = []
        real = self.proxy.upstream
        def flaky(root, action=None, signed=True, deadline=None):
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
        def dead(root, action=None, signed=True, deadline=None):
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
        for _ in range(5):
            self.call('RelativeMove', fov_move(0.25, 0)); self.proxy.idle()
        self.assertEqual(self.proxy.pulses, {})
        self.assertEqual(self.proxy.workers, set())

    def test_replacement_keeps_old_pulse_responsible_until_it_succeeds(self):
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
        release = self.hold()
        self.call('RelativeMove', fov_move(0.75, 0))
        self.wait_for(lambda: self.ops() == ['ContinuousMove'])
        old = self.proxy.pulses['profile_1']
        self.call('RelativeMove', fov_move(0.0, 0.0))              # nothing worth moving
        self.assertTrue(old.cancel.is_set())
        release.set(); self.proxy.idle()
        self.assertEqual(self.ops(), ['ContinuousMove', 'Stop'])

    def test_empty_plan_with_nothing_running_sends_nothing(self):
        self.call('RelativeMove', fov_move(0.0, 0.0))
        self.assertEqual(self.camera.requests, [])
        self.assertEqual(self.status(), 'IDLE')

    def test_generic_relative_move_replaces_pulse_only_when_accepted(self):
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
        real_call = self.proxy.pulse_call
        def slow(pulse, profile, body, urgent=False):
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
    def test_waiting_stop_goes_before_waiting_normal_calls(self):
        gate = p.Gate()
        order = []
        def worker(name, urgent, delay):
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
        gate = p.Gate()
        with gate.hold(False, 1):
            with self.assertRaises(p.Busy):
                with gate.hold(False, 0.05):
                    pass


class ConcurrencyTests(tp.Base):
    def test_socket_timeout_is_set_before_the_request_is_parsed(self):
        raw = request('GetNodes')
        conn = _socket(b'POST / HTTP/1.0\r\nContent-Length: ' + str(len(raw)).encode() + b'\r\n\r\n' + raw)
        p.Handler(conn, ('127.0.0.1', 1), SimpleNamespace(proxy=self.proxy))
        self.assertEqual(conn.calls[0], ('settimeout', 15))
        self.assertEqual(conn.calls[1], 'makefile')

    def test_connection_cap_answers_503_without_a_worker(self):
        server = p.BoundedServer(('127.0.0.1', 0), p.Handler, max_clients=1)
        try:
            self.assertTrue(server.slots.acquire(blocking=False))
            conn = _socket(b'')
            server.process_request(conn, ('127.0.0.1', 1))
            self.assertIn(b'503', conn.output.getvalue())
        finally:
            server.server_close()

    def test_slow_body_hits_the_total_deadline(self):
        class Slow(io.BytesIO):
            def read(self, n=-1):
                time.sleep(0.02)
                return b'x'
        handler = p.Handler.__new__(p.Handler)
        handler.rfile = Slow()
        with self.assertRaises(ValueError):
            handler.read_body(1000, time.monotonic() + 0.1)

    def test_busy_upstream_times_out_with_504_not_a_hang(self):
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
