"""Light scripted SOAP camera for protocol and fault cases (the physical simulator is simcam.py)."""
import copy
import io
import xml.etree.ElementTree as ET

import proxy as p
from simcam import verify_wsse


def response(op, inner=''):
    return p.serialize(p.soap(ET.fromstring(f'<p:{op}Response xmlns:p="{p.PTZ}" xmlns:tt="{p.TT}">{inner}</p:{op}Response>')))


class ScriptedCamera:
    """Authenticates every request with an independent digest check, records what arrived and answers
    from `responses[op] = (http_status, bytes)` (default: an empty 200 response). It is both a urllib
    opener replacement (`open`) and the dispatch behind an HTTP handler (`respond`)."""

    def __init__(self, user='admin', password='camera-secret'):
        self.user, self.password = user, password
        self.requests, self.roots, self.headers_seen, self.responses = [], [], [], {}

    def respond(self, data, headers):
        root = p.parse(data)
        if not verify_wsse(root, self.user, self.password):
            return 401, b'Unauthorized'
        body = root.find(p.q(root.tag[1:].split('}')[0], 'Body'))[0]
        self.requests.append(copy.deepcopy(body))
        self.roots.append(root)
        self.headers_seen.append(dict(headers))
        op = p.local(body.tag)
        return self.responses.get(op, (200, response(op)))

    def open(self, req, timeout=None):
        code, payload = self.respond(req.data, req.header_items())
        reply = io.BytesIO(payload)
        reply.code = code
        reply.headers = {'Content-Type': 'application/soap+xml'}
        return reply
