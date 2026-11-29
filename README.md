# ptz4frigate

**Make Tapo PTZ cameras (and other cameras with the same limitation) work with Frigate
autotracking.**

Frigate NVR can only autotrack with a PTZ camera that supports ONVIF
`RelativePanTiltTranslationSpace` of type `TranslationSpaceFov`. Many inexpensive PTZ cameras,
including TP-Link Tapo models such as the C500, offer only the generic relative space, so Frigate
reports "FOV relative movement not supported" and disables autotracking for them.
`ptz4frigate` is an ONVIF SOAP proxy that sits between Frigate and the camera: it advertises
`TranslationSpaceFov`, converts Frigate's FOV RelativeMoves into generic moves through calibrated
tables, emulates `MoveStatus` (which these cameras report as UNKNOWN), and passes every other call
through. Point Frigate's `onvif` host and port at the proxy instead of the camera, calibrate once,
and autotracking works. The proxy uses only the Python standard library.

> Not affiliated with or endorsed by the Frigate project or TP-Link. Frigate and Tapo are
> trademarks of their respective owners.

Frigate FOV unit: 1.0 = shift the view by half a frame.

## Status: beta

- Tested on a Tapo C500 (firmware 1.3.7) with Frigate 0.18.3.
- Works well for targets at a distance.
- Close-range tracking is limited by Frigate's move, wait, look loop. An optional patch for
  Frigate is in [`frigate-patch/`](frigate-patch/).
- Continuous mode (for cameras with no RelativeMove) is experimental.

## How it works

- Frigate sends a RelativeMove in FOV space. The proxy looks up per-axis calibration tables
  (measured by `calibrate.py`) and forwards a generic-space RelativeMove to the camera.
- The camera does not report when a move ends, so the proxy answers `GetStatus` with an emulated
  MOVING/IDLE `MoveStatus` based on the expected move duration.
- Authentication failures latch: after one upstream 401/403 the proxy stops sending requests, to
  avoid locking the camera account.

## Quick start

1. Create `.env` next to `compose.yaml` (all values are read by Docker Compose):

   ```sh
   CAMERA_URL=http://192.0.2.10:2020/onvif/service   # camera ONVIF service URL
   CAMERA_USER=admin
   CAMERA_PASSWORD=...                                # camera account
   FRIGATE_ONVIF_PROXY_USER=frigate_proxy             # credentials Frigate will use against the proxy
   FRIGATE_ONVIF_PROXY_PASSWORD=...
   PUBLIC_URL=http://192.0.2.20:8899/onvif/service    # address of the proxy as Frigate sees it
   ```

2. Copy `config.example.json` to `config.json`, then start the proxy:

   ```sh
   cp config.example.json config.json
   mkdir -p state && chmod 700 state
   docker compose up -d --build
   ```

   The container runs as uid 65534, so `state/` must be writable by it (for example
   `chown 65534:65534 state`).

3. Calibrate (needs `numpy` and `opencv-python-headless`; see [CALIBRATION.md](CALIBRATION.md)).
   Run `--dry-run` first, then merge the resulting fragment into `config.json`:

   ```sh
   export CAMERA_PASSWORD='...'
   python calibrate.py --onvif-url http://192.0.2.10:2020/onvif/service --user admin \
     --snapshot-url 'http://frigate.example:5000/api/front_door/latest.jpg?h=360' \
     --return-preset 1 --out calibration_fragment.json
   ```

4. Point Frigate's `onvif` `host` and `port` at the proxy (port 8899) and merge
   [`frigate-snippet.yaml`](frigate-snippet.yaml) into your camera config. Enable autotracking
   only after calibration, and make sure `"read_only": false` is set in `config.json` (the default is `true`, which blocks
   movement commands; `config.example.json` already sets `false`). Restart the proxy after editing `config.json`.

## Running the tests

    python3 -m unittest        # from the repo root, no network, about 60 s

The calibration and simulator tests need `numpy` and `opencv-python-headless`. Tests use
`tests/fixtures/config.json` (uncalibrated) or in-test configs, never a live `config.json`.

## Configuration reference

`config.example.json` shows every key. Existing configs keep working unchanged: all new keys are optional.

### `relative_mode` (default `"native"`)

- `native`: the FOV RelativeMove is converted with the per-axis piecewise tables in
  `calibration.pan` / `calibration.tilt` into a `TranslationGenericSpace` RelativeMove (camera must support it).
- `continuous`: for cameras with no RelativeMove. The proxy answers Frigate immediately with a
  synthetic `RelativeMoveResponse` and runs a pulse in a worker thread: ContinuousMove with signed
  velocities, then Stop after `|fov| / units_per_second` seconds per axis. When the two axes need
  different durations the shorter axis is zeroed first (ContinuousMove with that velocity 0) and Stop
  is sent at the end. The FOV translation space is added to the advertised GetNodes/GetConfigurationOptions
  if the camera lists none.

### `continuous` block (used when `relative_mode` is `continuous`)

| key | default | meaning |
|---|---|---|
| `pan_velocity`, `tilt_velocity` | 0.5 | velocity magnitude sent (0 < v <= 1) |
| `pan_units_per_second`, `tilt_units_per_second` | required | FOV units travelled per second at that velocity. **A negative value inverts the axis** (there is no separate invert flag) |
| `latency_s` | 0.0 | camera keeps moving this long after Stop; each pulse is shortened by it |
| `min_pulse_s` | 0.05 | axes whose pulse is shorter (after latency) are skipped |
| `max_pulse_s` | 5.0 | optional safety cap on one pulse |

Rules: the axis `deadband` from `calibration` (zoom-aware, see below) applies; `k`, `table` and
`minimum_step` are native-mode only. The velocity space URI is learned from the camera's
`ContinuousPanTiltVelocitySpace` (GetConfigurationOptions/GetNodes), default `VelocityGenericSpace`.
A new RelativeMove cancels the pulse in flight (the new ContinuousMove supersedes it, no Stop in between);
a client Stop/AbsoluteMove/ContinuousMove/GotoPreset also cancels it. `MoveStatus` reports MOVING for the
pulse duration plus `move_status.base_seconds`. An upstream fault during a pulse is logged, aborts it and
tries one Stop; an auth failure latches exactly as for any other call. A Zoom component in a continuous-mode
RelativeMove is dropped (Frigate uses absolute zoom).

### Per-zoom calibration (optional)

    "calibration": {"pan": {...}, "tilt": {...},
                    "zoom_levels": [{"zoom": 0.0, "pan": {...}, "tilt": {...},
                                     "continuous": {"pan_units_per_second": 0.5, "tilt_units_per_second": 0.5}},
                                    {"zoom": 1.0, "pan": {...}, "tilt": {...}}]}

`zoom` is the ONVIF Position/Zoom x value. The proxy tracks the last known zoom from GetStatus responses
and from AbsoluteMove / RelativeMove zoom requests that succeed. Between two levels the *translated outputs*
are interpolated linearly (not the tables); outside the range the nearest level is used; with no known zoom
(or no levels) the base `pan`/`tilt` tables apply. A level may omit `pan` or `tilt` (base is used); axis
fields default to `k=1, deadband=0, minimum_step=0, table=[]`. The optional per-level `continuous` block
overrides `*_units_per_second` for continuous mode (interpolated the same way). Zoom commands pass through untouched.

### Configuration v2 and migration

The proxy accepts legacy v1 files and normalizes them using the shared,
standard-library-only `schema.py`. To inspect and save an explicit migration:

```sh
python3 schema.py config.json --out config-v2.json
python3 schema.py config-v2.json --apply calibration.json --out applied-v2.json
```

Outputs must be new files. Applying calibration replaces `calibration`,
`continuous`, `move_status`, and `relative_mode`; it preserves `read_only`, `strip_speed`
and `move_status.sequential_axes` (operator settings that calibration does not measure).
Credentials remain in the existing environment variables, outside JSON.
Unknown keys, non-boolean flags, numeric strings, and non-finite numbers are rejected.

The v2 keys are:

* `version`: integer `2`; `read_only`: boolean (default `true`);
  `relative_mode`: `native` (default) or `continuous`.
* `strip_speed`: boolean (default `false`). When `true`, the optional `Speed` element is
  removed from forwarded RelativeMoves. Frigate always sends `Speed x=1 y=1`; the Tapo C500
  then crawls (about 0.005 generic units per second) and a newer move replaces it before tilt
  runs. Without `Speed` the C500 moves at its default speed and lands within 0.0005 units.
* `calibration.pan` and `.tilt`: `invert` (default `false`), `k` (default `1`),
  `deadband_fov` (default `0`), `minimum_generic_step` (default `0`), and
  `table` (default `[]`, ordered `[fov, generic]` pairs including `[0, 0]`).
* `calibration.zoom_levels`: array (default `[]`) of `zoom` (0 to 1), optional
  `pan` and `tilt` models, and optional `continuous.pan` / `.tilt` rate models.
* `continuous`: `min_pulse_s` (default `0.05`), `max_pulse_s` (default `5`),
  and `pan` / `tilt`, each with `velocity` (default `0.5`), required
  `fov_per_second`, and `offset_s` (default `0`). Both axes are required in
  continuous mode. Rates and velocities are strictly positive magnitudes.
* `move_status`: `emulate` (default `true`), `base_seconds` (default `1`),
  `pan_seconds_per_generic_unit` and `tilt_seconds_per_generic_unit` (default `3`),
  `other_move_seconds` (default `4`), `sequential_axes` (default `false`; set `true` for
  cameras that run pan then tilt, such as the C500, so the emulated duration is
  `base + pan + tilt` instead of `base + max(pan, tilt)`).

FOV `1` means half a frame; positive pan is camera right, positive tilt is camera
up. Only `invert` changes direction. Table coordinates retain signs for directional
asymmetry, but each pair's input and output signs agree. Zoom cannot change an
axis's inversion. Continuous duration is `abs(fov) / fov_per_second + offset_s`,
subject to pulse limits: `offset_s` is startup delay, not motion after Stop.

Migration renames `deadband`, `minimum_step`, `*_seconds_per_unit`, and
`*_units_per_second` to the explicit units above. Negative table outputs or
negative `k` become `invert`; negative velocity and rate signs combine (two
negatives cancel). A table takes precedence over unused `k`, as before.
Conflicting measured native/continuous direction is rejected in continuous mode
and warned about in native mode, whose native command direction is preserved.
Legacy `latency_s` becomes each axis's `offset_s`: continuous timing deliberately
changes from subtraction to addition. Existing native translations are unchanged.
Calibration results that cannot validate are retained in reports only.

## Frigate tips

Settings that mattered in practice (details and measurements for the Tapo C500 in
[`examples/tapo-c500-NOTES.md`](examples/tapo-c500-NOTES.md)):

- Frigate sends `Speed x=1 y=1` with every RelativeMove. Some cameras (the C500) then move far
  slower than their default speed, so Frigate's next move replaces the unfinished one. Try
  `strip_speed: true` first if tracking lags or one axis never moves.
- If the camera runs pan and tilt one after the other, set `move_status.sequential_axes: true`.
  `base_seconds` must cover the move plus the stream latency, because Frigate judges the next
  move on frames taken after MoveStatus turns IDLE.
- Do not compensate lag by scaling the calibration tables up uniformly: a 1.5x/2x gain oscillated
  on the real camera. Use Frigate's velocity prediction (`movement_weights`) instead.
- Frigate aims at the bounding-box centre; at close range a box clipped by the frame edge makes
  the camera cut off the head. Pick a rest preset with headroom, and a short `timeout` so the
  camera recovers sooner after losing a close target.
- `calibrate_on_startup` needs the proxy's local answer to zero moves (see below).

## Runtime behaviour notes (proxy)

- A `RelativeMove` with nothing to move (both axes below 1e-6, or both inside the calibrated deadband, and no zoom) is answered locally with an empty `RelativeMoveResponse` and never forwarded; a zero component in a non-zero move is sent as exactly 0. (Frigate `calibrate_on_startup` sends 0,0 and the Tapo C500 answers HTTP 400.) MoveStatus stays IDLE.
- Continuous mode: every `ContinuousMove` carries a camera-side `Timeout` (planned seconds + 2 s). MoveStatus is MOVING from the moment a pulse is queued until a confirmed Stop plus `base_seconds`; a Stop that cannot be delivered is retried 3 times and the status stays MOVING until the camera-side timeout has passed. A replacement pulse takes over only after its first `ContinuousMove` succeeds; a pan/tilt client command (Stop, AbsoluteMove, ContinuousMove, GotoPreset, generic RelativeMove) cancels a pulse only after the camera accepted it; zoom-only commands never cancel one.
- Zoom is invalidated by GotoPreset, relative zoom, zoom velocity and a zoom Stop, and re-read with `GetStatus` before the next FOV move; while unknown, the base tables apply.
- Authentication latching looks only at HTTP 401/403 and decoded SOAP fault codes (`ter:NotAuthorized`, `wsse:FailedAuthentication`, ...), never at free text.
- Responses and faults use the request's SOAP version; the `Content-Type` always matches the UTF-8 bytes sent. At most 32 concurrent connections (others get 503), 15 s socket timeout from accept, 30 s per-request budget.
- The image must contain `proxy.py`, `schema.py` and `motion.py`.

## Calibration

See [CALIBRATION.md](CALIBRATION.md) for `calibrate.py` (automatic calibration from camera
snapshots) and its safety rules. A measured example is in `examples/`.

## Tested cameras

| Camera | Firmware | Frigate | Mode | Notes |
|---|---|---|---|---|
| Tapo C500 | 1.3.7 | 0.18.3 | native | [`examples/tapo-c500-NOTES.md`](examples/tapo-c500-NOTES.md); needs `strip_speed` and `sequential_axes` |

Pull requests with other cameras are welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Development

`proxy.py`, `schema.py` and `motion.py` are standard library only. `calibrate.py` and
`simcam.py` (a simulated camera used by the tests) need numpy and OpenCV. Run
`python3 -m unittest` before sending changes.

## Security notes

- Credentials come only from environment variables (`.env`, not committed). They are never
  stored in `config.json`.
- Frigate must authenticate to the proxy with WS-Security credentials (`FRIGATE_ONVIF_PROXY_*`).
  Use a password unrelated to the camera's.
- The proxy speaks plain HTTP and is meant for a trusted LAN only. Do not expose port 8899 to
  the internet.
- Tapo cameras lock the account for about 30 minutes after repeated failed logins. The proxy and
  `calibrate.py` therefore never retry an authentication error; fix the credentials, then clear
  the latch by deleting `state/auth-failed` and restarting.
- The container runs as an unprivileged user with a read-only filesystem and no capabilities.

## License

MIT, see [LICENSE](LICENSE). The patch in `frigate-patch/` modifies Frigate, which has its own
MIT license; see that folder's README.

## About the author

Created by Francisco Perdigon Romero (https://github.com/fperdigon), founder of Core AI (https://core-ai.net), a company specializing in privacy-focused enterprise AI solutions.
