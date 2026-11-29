# Tapo C500 with Frigate 0.18.3: field notes

Camera: Tapo C500, firmware 1.3.7 Build 260424. NVR: Frigate 0.18.3, detect stream 640x360 at 5 fps,
autotracking `track: [person]`, `zooming: disabled`. Everything below was measured on the real camera
in November 2026; the numbers come from the test installation.

## Camera behaviour

- **Generic relative moves only.** The C500 advertises `TranslationGenericSpace` but not
  `TranslationSpaceFov`, which Frigate autotracking requires. This proxy bridges that gap.
- **MoveStatus is always UNKNOWN.** Frigate needs MoveStatus to know when a move ended, so the proxy
  emulates it (`move_status.emulate`).
- **Tilt is inverted.** Positive generic tilt moves the camera down. `calibrate.py` detects this and
  sets `invert: true`.
- **Pan runs first, then tilt.** A RelativeMove with both axes is executed as a pan followed by a tilt,
  not simultaneously. Without `Speed`, each axis takes about 0.5 to 0.8 s for 0.1 to 0.2 generic units,
  plus about 0.3 s onset, and lands within 0.0005 units of the command. Use
  `move_status.sequential_axes: true` so the emulated duration is `base + pan + tilt`.
- **`Speed` makes it crawl.** With the `Speed PanTilt x=1 y=1` element that Frigate always sends, the
  same moves ran at about 0.005 generic units per second: (0.1, 0.1) panned 0.045 in 9 s and tilt never
  started. Frigate's next move (about 2.5 s later) replaced the crawling one, so tilt almost never ran.
  This was the root cause of "the camera only follows horizontally" and "it never centres vertically".
  Use `strip_speed: true`.
- **Zero moves are rejected.** A RelativeMove of (0, 0) returns HTTP 400. Frigate's
  `calibrate_on_startup` starts with one, and the unhandled fault crashed Frigate's startup. The proxy
  now answers such moves locally.
- **Small tilt steps are unreliable.** Steps of 0.05 generic or less all moved about 0.016 FOV and did
  not repeat; steps of 0.1 or more are tight.
- **Mechanical upper tilt stop.** From the original rest preset the camera could tilt up only about
  1.25 frame heights. A person walking far up the driveway ends up above the frame with the camera at
  its stop. Choose a rest preset with headroom.
- **Timing.** The detect stream shows a move about 1.1 to 1.3 s after the command and is settled 1.7 to
  2.3 s after it; about 1.1 s of that is stream latency. GotoPreset from far away settles in about
  2.1 s.
- **Login lockout.** Tapo cameras lock out for about 30 minutes after failed logins. Never retry on an
  authentication error; the proxy latches instead.

## Calibration (calibrate.py, 2026-11-29)

Run with `--steps 0.015,0.02,0.05,0.1,0.2,0.3 --repeats 2 --measure-continuous --return-preset 1`,
frame source Frigate `latest.jpg?h=360`. Residual after return: 0.62% of the frame. The result is
`tapo-c500-calibration.json` (a v1 file; the proxy migrates it).

- **Pan:** repeatable and near-linear; matches manual measurements within about 5%
  (generic 0.2 -> 0.533 FOV auto vs 0.532 manual).
- **Tilt:** inverted, detected automatically. The first tool version set the deadband to 0.0162 FOV
  (the FOV of the largest noisy step), which was overridden by hand to 0.05. The current rule uses the
  smallest step that is repeatable in both directions and gives 0.1 generic / about 0.086 FOV on this
  data.
- **Continuous mode** works mechanically but is imprecise on this camera (pan reached 63% of the
  request at velocity 0.2, tilt barely moved). Use `relative_mode: native` for the C500.

## Tuning tested on the real camera

- **Blanket gain (lead factor) oscillates.** Closed-loop test on a fixed scene feature: x1.0 converged
  in 3 moves; x1.5 ping-ponged (pan error -0.47, +0.38, -0.30, +0.22, -0.11); x2.0 oscillated
  permanently (+/-0.46 to 0.56). Do not scale the tables up uniformly. (These runs predate
  `strip_speed`, so part of the instability came from moves being cut short.)
- **MoveStatus timing.** `base_seconds` 2.0 and 1.0 s per generic unit per axis (sequential) give a
  Frigate move cycle of about 2.5 s, down from about 4.1 s, without oscillation.

Proxy settings used for this camera (calibration tables omitted; see
`tapo-c500-calibration.json`):

```json
{
  "version": 2,
  "relative_mode": "native",
  "strip_speed": true,
  "move_status": {
    "emulate": true,
    "base_seconds": 2.0,
    "pan_seconds_per_generic_unit": 1.0,
    "tilt_seconds_per_generic_unit": 1.0,
    "other_move_seconds": 2.6,
    "sequential_axes": true
  }
}
```

## Frigate 0.18.3 autotracking behaviour that matters

Read from `frigate/ptz/autotrack.py` and `frigate/ptz/onvif.py` in the 0.18.3 image.

- Frigate sends one RelativeMove with both axes and `Speed x=1 y=1`; the proxy forwards both axes in one
  generic call.
- It aims at the bounding-box centre. When a person is close, the box is clipped at the bottom edge,
  so the camera centres the torso and cuts off the head.
- `_enqueue_move` clips each axis to +/-1 FOV (half a frame) and drops the remainder; there is no
  follow-up correction move.
- Velocity prediction (Norfair/Kalman velocity) runs only when `movement_weights` is set.
  `movement_weights` has six numbers: min_zoom, max_zoom, intercept, coef0, coef1, zoom_time. Frigate
  predicts `time = coef0 * intercept + coef1 * (|pan| + |tilt|)` and aims at
  `box + fps * time * velocity`. Velocity is rejected when it is too large, inconsistent across box
  corners, or too noisy.
- The reacquire branch only adopts a new tracked object when
  `intersection_over_union(prev_region, new_box) < 0.2`, which looks inverted relative to its own
  comment. A tracker ID switch at close range is therefore ignored until `timeout`; a short `timeout`
  (4 s here) recovers sooner.

## Walk tests (2026-11-29)

1. **First test, before `strip_speed`.** Pan followed; tilt requests of up to 0.95 FOV were sent but
   barely executed, so the camera never centred vertically. Root cause: the `Speed` crawl plus
   pan-then-tilt execution.
2. **Second test, with `strip_speed`, `sequential_axes` and a rest preset aimed farther out.**
   Tracking became much faster, and at distance the target stays centred both horizontally and
   vertically. The remaining problems are all at close range: the head is cut off (box-centre aiming
   with a clipped box), fast close movement is hard to follow, and moving to the right at close range
   loses the target entirely.

## Close-range analysis and fix (2026-11-29, after the second walk test)

Measured from the proxy log, event paths and recording frames:

- **Head cut:** a close box spans about 0 to 0.98 of the frame height, so its centre is mid-frame;
  Frigate requested tilt of about 0.017, below the 0.05 FOV deadband, and the camera never tilted.
- **Wrong-way first move:** without prediction Frigate aims where the person was; walking in from one
  side produced a first pan in the opposite direction (-0.575 while walking right, +0.09 while
  walking left).
- **Blind windows:** the camera is physically still about 0.5 s after a move, but the emulated
  MoveStatus (2.0 s + 1.0 s per generic unit) keeps Frigate from acting for about 2.2 s. Near targets
  crossed the frame edge inside that window. Close sideways speed was 0.14 to 0.27 frame widths per
  second; with one move of at most half a frame every ~2.6 s the ceiling is about 0.19 frame widths
  per second.
- **Losing the target to the right:** not a direction bug (the pan table is symmetric, +0.659 FOV became
  +0.241 generic as calibrated). The target walked off the right edge during a blind window, and Frigate never
  tries again after a loss: the object stays "disappeared" for 5 s, then the camera returns to the
  preset.
- **ID switch:** while the old object is disappeared, a new ID matches no branch; afterwards the
  `IoU < 0.2` reacquire test rejects exactly the large overlapping box.

Fix: a patched Frigate `autotrack.py`, see [`../frigate-patch/`](../frigate-patch/). Targets under
40% of the frame height keep upstream behaviour; above that (ramped to 70%) it aims near the head,
leads by a bounded horizontal velocity, pans fully toward a side edge the target is leaving, uses a
wider deadband, adopts a new ID after 0.8 s, and makes one chase pan after a loss at an edge.

Open question: `base_seconds` 2.0 sets the follow ceiling. Lowering it speeds up close tracking but
must still cover the ~1.1 s stream latency, or Frigate will judge frames taken mid-move.
