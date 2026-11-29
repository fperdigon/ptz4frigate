# Contributing

Bug reports and pull requests are welcome. The proxy itself (`proxy.py`, `schema.py`,
`motion.py`) is standard library only; keep it that way. `calibrate.py` and `simcam.py` may
use numpy and OpenCV.

Run the test suite before sending a change:

    python3 -m unittest

## Adding a camera

The most useful contribution is a report for a camera that is not in the README table.

1. Run `calibrate.py --dry-run` first, then a real run (see `CALIBRATION.md`).
2. Try it with Frigate autotracking and note what you needed (`strip_speed`,
   `move_status.sequential_axes`, `base_seconds`, rest preset).
3. Open a pull request adding:
   - the calibration fragment and the generated report (`*_report.md`) under `examples/<model>-calibration.json`;
   - short notes in `examples/<model>-NOTES.md` (firmware, Frigate version, quirks, what worked);
   - a row in the "Tested cameras" table in the README.

Remove credentials, IP addresses and camera names from anything you share. Or open an issue
with the "Camera report" template and the same information.
