# Auto-calibration (`calibrate.py`)

Measures a PTZ camera and writes the calibration block that `proxy.py` reads. Run it
from a host that can reach both the camera and a frame source. Requires `numpy` and
`opencv-python-headless` (not needed by the proxy itself, which stays standard-library only).

## Run

```sh
export CAMERA_PASSWORD='...'
python calibrate.py --onvif-url http://192.0.2.10:2020/onvif/service --user admin \
  --snapshot-url 'http://127.0.0.1:5000/api/front_door/latest.jpg?h=360' \
  --return-preset 1 --out calibration_fragment.json
```

Always do a read-only check first: add `--dry-run` (auth, status, presets, node spaces, frame
quality; nothing moves). Merge the resulting fragment into `config.json` (keys `calibration`,
`move_status`, and, for continuous cameras, `relative_mode` and `continuous`).

Frame source (pick one): `--snapshot-url` (Frigate `/api/<cam>/latest.jpg`, go2rtc `frame.jpeg`),
`--rtsp-url`, or by default the camera's own `GetSnapshotUri`. Other useful flags: `--steps`,
`--repeats`, `--max-step` (default 0.3), `--min-interval` (default 2.5 s), `--zoom-levels 0,0.5,1`,
`--measure-continuous`, `--mode auto|native|continuous`, `--profile auto`.

Outputs: the fragment (`--out`), `<out>_report.json` and `<out>_report.md` (measurement table,
sign, minimum step, spread, settle, Position units, residual after return).

## Safety rules (hard-coded)

- One `GetStatus` first. Any 401/403 or auth fault aborts the run and the client refuses to send
  anything else. Auth is never retried (Tapo locks the account for about 30 minutes).
- Only these calls are ever sent: GetStatus, GetPresets, GetNodes, GetProfiles, GetSnapshotUri,
  RelativeMove, ContinuousMove, Stop, GotoPreset, AbsoluteMove. Anything else raises before
  leaving the process.
- Every generic value and velocity is capped at `--max-step`; steps above it are refused at startup.
- At least `--min-interval` seconds between motion commands (Stop is exempt so a continuous
  pulse can end on time).
- On any exit path (`finally`): Stop, then `GotoPreset <--return-preset>` or `AbsoluteMove` to the
  recorded start Position, then closed-loop visual correction against the start frame until the
  feature-matched offset is below 1 percent of the frame (max 8 iterations). The residual is
  reported. Note: with `--return-preset` the correction still targets the start view, not the preset.

## How each fact is measured

- Image shift: ORB features, Lowe ratio test, RANSAC homography; the shift is where the image
  centre lands. Phase correlation is computed per move only as a cross-check
  (`phase_correlation_disagreements` in the report) because tilting changes perspective.
- FOV units follow Frigate: `pan = -2*dx/width`, `tilt = 2*dy/height` (+pan = camera right,
  +tilt = camera up).
- Sign: sign of the summed `direction * measured FOV` over all steps. If negative the axis is
  inverted and the table pairs (FOV, generic) already carry the negated generic values.
- Minimum step: a camera fault (for example `ter:InvalidArgVal`) marks a step as rejected. A
  step the camera accepts but that moves less than about 0.15 percent of the frame is
  `ignored`. `minimum_step` is the smallest step accepted and moving in both directions; if the
  ladder floor itself is accepted the true floor may be lower (add a smaller `--steps` value to
  probe it).
- Spread: peak-to-peak divided by the mean over the repeats of one (direction, step). Steps of
  0.1 or less with spread above 15 percent mark the axis `closed_loop_only` in the report and raise
  the deadband to the FOV of the largest noisy step.
- Table: per-direction means made monotonic (pool-adjacent-violators), symmetrised unless the
  up/down (left/right) difference is above 10 percent at steps of 0.05 or more, cut at FOV 1.0 by
  interpolation. The proxy clamps larger requests to the last point, so nothing beyond the tested
  generic range is ever commanded.
- Settle: the frame source is polled every `--poll-interval` (0.2 s); motion is the mean absolute
  difference of consecutive downscaled frames above 2.5 times the static noise. Onset is the first
  moving frame, settle the last moving frame, and a move is finished after `--quiet-s` of calm.
  Resolution is one poll interval. `move_status` uses the upper envelope (base + per-unit slope)
  plus 0.3 s.
- Position units: `GetStatus` before and after every move; the report gives Position change per
  FOV unit and a correlation. Low correlation means the camera dead-reckons that axis.
- Continuous mode (`--measure-continuous`, or automatic when the node lists no relative
  translation space or RelativeMove returns ActionNotSupported): ContinuousMove at
  `--cont-velocity` for several durations, then Stop. A line fit of shift against elapsed time
  gives `units_per_second` (FOV per second at that velocity) and `latency_s` (x-intercept).
  `pan_velocity` is signed: negative when the axis is inverted. `min_pulse_s` is the latency plus
  the time to move about 0.02 FOV.
- Zoom (`--zoom-levels`): `AbsoluteMove` with Zoom only, then the same ladder at each level.
  Entries land in `calibration.zoom_levels`. Needs a camera that reports a zoom Position.

## Simulator and tests

`simcam.py` is a simulated ONVIF camera (SOAP server plus JPEG snapshot) rendering a textured
scene through a rotating pinhole model. Configurable: gain curves, inversion, asymmetry,
repeatability noise, minimum-step fault, settle delay, MoveStatus flavour, zoom, no-RelativeMove.
Tests use a virtual clock so they finish quickly:

```sh
python -m unittest tests.test_calibrate     # about 70 s
```

## Limitations

- Needs a textured, static scene (no people or traffic moving through the picture).
- A stale snapshot (cached by a proxy) looks like a quiet picture; keep `--quiet-s` at 0.8 s or more.
- Steps whose shift exceeds about half a frame lose feature overlap; the ladder stops at FOV 1.0.
- Per-zoom pan/tilt are measured at the recorded start pan/tilt only.
- The simulator models the pinhole geometry, not real lens distortion or motor backlash.

### Cleanup and request guarantees

All numeric options are checked before any network request. With `--profile auto`,
`GetProfiles` necessarily precedes the `GetStatus` authentication/status check.
After motion, cleanup attempts Stop and the recorded home command independently;
frame failure cannot suppress either command. A latched credential rejection is
the exception: no further credentialed request is sent, including cleanup.
An initial HTTP Digest challenge is handled by the HTTP authentication handler;
a final 401/403 response latches the shared SOAP/snapshot credential state.

Home arrival requires Position agreement or a successful visual check, not just
SOAP acceptance. Position agreement is evidence, not proof of physical arrival.
Unconfirmed Stop/home cleanup produces a non-zero CLI exit. Optional visual
corrections use fresh observations between bounded moves. Continuous corrections
are capped at five seconds each and twenty seconds of total commanded pulse time.
Measurement/overlap failures stop the ladder; continuous measurements alternate
opposite pulses with a drift check after each pair.
