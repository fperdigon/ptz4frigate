import io
from unittest.mock import patch


class SimulatorTransport:
    def __init__(self, sim):
        self.sim = sim

    def open(self, request, timeout=None):
        if request.data is None:
            code, body = 200, self.sim.jpeg()
            content_type = 'image/jpeg'
        else:
            code, body = self.sim.handle(request.data)
            content_type = 'application/soap+xml'
        reply = io.BytesIO(body)
        reply.code = code
        reply.headers = {'Content-Type': content_type}
        return reply


class OfflineServer:
    """Exercise real XML/auth/JPEG paths without opening any sockets."""
    def __init__(self, sim):
        self.onvif_url = 'http://simulator.invalid/onvif/service'
        self.snapshot_url = 'http://simulator.invalid/snapshot.jpg'
        sim.snapshot_url = self.snapshot_url
        self.patch = patch('urllib.request.build_opener', return_value=SimulatorTransport(sim))

    def start(self):
        self.patch.start()
        return self

    def stop(self):
        self.patch.stop()
