"""Real and deterministic clocks; no dependencies, shared by calibrate.py, simcam.py and the tests."""
import threading
import time


class RealClock:
    """Provide monotonic time and real blocking sleeps without instance state."""

    def now(self):
        """Read the system monotonic clock.

        Returns:
            float: elapsed seconds from an unspecified monotonic reference.
        """
        return time.monotonic()

    def sleep(self, seconds):
        """Pause the current thread for a positive duration.

        Args:
            seconds: float duration in seconds; nonpositive values do not sleep.

        Returns:
            None.

        Side effects:
            Block the current thread when seconds is positive.
        """
        if seconds > 0:
            time.sleep(seconds)


class VirtualClock:
    """Provide deterministic fake time shared with the simulator.

    Store time in _t and protect access with _lock; sleep() just advances time.

    Args:
        start: float initial clock reading in seconds, defaulting to 1000.0.
    """

    def __init__(self, start=1000.0):
        """Initialize the fake clock and its synchronization lock.

        Args:
            start: float initial clock reading in seconds, defaulting to 1000.0.

        Returns:
            None.

        Side effects:
            Set instance time and create its lock.
        """
        self._t, self._lock = start, threading.Lock()

    def now(self):
        """Read the current simulated time under the clock lock.

        Returns:
            float: simulated clock reading in seconds.

        Side effects:
            Acquire and release the clock lock.
        """
        with self._lock:
            return self._t

    def sleep(self, seconds):
        """Advance simulated time by a positive duration.

        Args:
            seconds: float duration in seconds; nonpositive values leave time unchanged.

        Returns:
            None.

        Side effects:
            Acquire the clock lock and advance instance time for positive durations.
        """
        if seconds > 0:
            with self._lock:
                self._t += seconds
