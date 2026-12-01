"""Light scripted SOAP camera for protocol and fault cases (the physical simulator is simcam.py)."""
import copy
import io
import xml.etree.ElementTree as ET

import proxy as p
from simcam import verify_wsse


def response(op, inner=''):
    """Build a serialized SOAP response envelope for a PTZ operation.

    Args:
        op: operation name; the body element is <op>Response in the PTZ namespace.
        inner: XML string placed inside the response element (default empty).

    Returns:
        bytes of the serialized SOAP envelope.
    """
    return p.serialize(p.soap(ET.fromstring(f'<p:{op}Response xmlns:p="{p.PTZ}" xmlns:tt="{p.TT}">{inner}</p:{op}Response>')))


class ScriptedCamera:
    """Authenticates every request with an independent digest check, records what arrived and answers
    from `responses[op] = (http_status, bytes)` (default: an empty 200 response). It is both a urllib
    opener replacement (`open`) and the dispatch behind an HTTP handler (`respond`)."""

    def __init__(self, user='admin', password='camera-secret'):
        """Create a scripted camera with empty recordings and no scripted responses.

        Args:
            user: username the digest check expects.
            password: password the digest check expects.
        """
        self.user, self.password = user, password
        self.requests, self.roots, self.headers_seen, self.responses = [], [], [], {}

    def respond(self, data, headers):
        """Authenticate a SOAP request, record it and return the scripted reply.

        Args:
            data: request body bytes.
            headers: request headers (any iterable accepted by dict()).

        Returns:
            (http_status, body bytes): (401, b'Unauthorized') when the WS-Security digest is wrong, otherwise
            responses[op] if scripted, else (200, an empty response for the operation).

        Side effects: appends to requests, roots and headers_seen on authenticated requests.
        """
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
        """Act as a urllib opener: answer a request object with the scripted reply.

        Args:
            req: urllib request exposing .data and header_items().
            timeout: ignored.

        Returns:
            File-like BytesIO of the payload with .code set to the status and a SOAP Content-Type in .headers.

        Side effects: records the request as respond() does.
        """
        code, payload = self.respond(req.data, req.header_items())
        reply = io.BytesIO(payload)
        reply.code = code
        reply.headers = {'Content-Type': 'application/soap+xml'}
        return reply
