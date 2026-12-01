import io
from unittest.mock import patch


class SimulatorTransport:
    """Fake urllib opener that serves requests from a simulator object.

    Attributes:
        sim: simulator providing jpeg() for snapshots and handle(data) for SOAP bodies.
    """
    def __init__(self, sim):
        """Store the simulator to serve from.

        Args:
            sim: simulator providing jpeg() and handle(data).
        """
        self.sim = sim

    def open(self, request, timeout=None):
        """Answer a request: a JPEG for body-less requests, else the simulator's SOAP reply.

        Args:
            request: urllib request; data is None for a snapshot GET.
            timeout: ignored.

        Returns:
            File-like BytesIO of the body with .code and .headers (Content-Type) set.
        """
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
    """Exercise real XML/auth/JPEG paths without opening any sockets.

    Attributes:
        onvif_url: fake ONVIF service URL (.invalid host).
        snapshot_url: fake snapshot URL, also set on the simulator.
        patch: unstarted patch replacing urllib.request.build_opener with a SimulatorTransport.
    """

    def __init__(self, sim):
        """Prepare the fake URLs and the opener patch (not yet active).

        Args:
            sim: simulator to serve; its snapshot_url attribute is set.

        Side effects: sets sim.snapshot_url.
        """
        self.onvif_url = 'http://simulator.invalid/onvif/service'
        self.snapshot_url = 'http://simulator.invalid/snapshot.jpg'
        sim.snapshot_url = self.snapshot_url
        self.patch = patch('urllib.request.build_opener', return_value=SimulatorTransport(sim))

    def start(self):
        """Activate the opener patch.

        Returns:
            self.

        Side effects: urllib.request.build_opener is replaced until stop().
        """
        self.patch.start()
        return self

    def stop(self):
        """Deactivate the opener patch.

        Side effects: restores urllib.request.build_opener.
        """
        self.patch.stop()
