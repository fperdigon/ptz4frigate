"""Real and deterministic clocks; no dependencies, shared by calibrate.py, simcam.py and the tests."""
import threading
import time


class RealClock:
    def now(self):
        return time.monotonic()

    def sleep(self, seconds):
        if seconds > 0:
            time.sleep(seconds)


class VirtualClock:
    """Deterministic fake time: sleep() just advances it. Shared with the simulator."""

    def __init__(self, start=1000.0):
        self._t, self._lock = start, threading.Lock()

    def now(self):
        with self._lock:
            return self._t

    def sleep(self, seconds):
        if seconds > 0:
            with self._lock:
                self._t += seconds
