# Frigate 0.18.3 close-range autotracking patch

This folder holds a patch for Frigate itself, not for the proxy: the proxy never sees the
bounding box, so size-aware behaviour has to live in Frigate. `autotrack-0.18.3-close-range.diff`
is the diff against upstream 0.18.3 `frigate/ptz/autotrack.py`.

## License notice

The diff modifies [Frigate](https://github.com/blakeblackshear/frigate), which is a separate
project licensed under the MIT License. The diff contains lines of upstream Frigate code as
context, and the patched file is a derivative of Frigate's `autotrack.py`. The upstream license
text and copyright notice are in
[Frigate's LICENSE file](https://github.com/blakeblackshear/frigate/blob/dev/LICENSE) and apply
to that code. The additions in this diff are released under this repository's MIT license
(see the top-level `LICENSE`). This project is not affiliated with or endorsed by the Frigate
authors.

## Usage

Apply the diff to a copy of Frigate 0.18.3 `frigate/ptz/autotrack.py` (for example
`patch autotrack.py < autotrack-0.18.3-close-range.diff`), then bind-mount the patched
file read-only over the original in your Frigate `docker-compose.yml`:

    - ./patches/autotrack.py:/opt/frigate/frigate/ptz/autotrack.py:ro

(`/opt/frigate` is where the official Frigate image keeps the `frigate` package; check with
`docker exec frigate python3 -c "import frigate; print(frigate.__file__)"` if in doubt).

**It is valid for Frigate 0.18.3 only** (tested with the `0.18.3-tensorrt` image).
On ANY Frigate upgrade: remove the mount first, then diff the new upstream
`autotrack.py` against `the saved original `autotrack.py``; re-apply `autotrack-0.18.3-close-range.diff`
only if upstream has not fixed the same problems, and re-test with a walk test.
A stale copy mounted over a newer Frigate will break autotracking or Frigate itself.

## What it changes (all hunks are marked `close-range`)
Only targets whose box is taller than 40% of the detect frame are affected
(ramped in up to 70%); small/far targets keep the upstream behaviour exactly.

1. Aim point: near targets aim near the head (box top kept 15% below the top
   edge) instead of the box centre; a box clipped at the top tilts up 0.3
   (at most 2 consecutive times, guard against the tilt limit).
2. Lead: horizontal velocity is fitted on the box x-centre over the last 1.2 s
   of samples taken since the camera last stopped; lead = v * 2.4 s, capped at
   0.6 (Frigate units), scaled by target size, ignored below 0.12 units/s.
3. Edge rule: a near box clipped by a side edge and not moving inward gets the
   maximum pan (1.0) toward that edge; while its direction is unknown it waits.
4. Dead band: near targets move only for |pan| or |tilt| >= 0.25 (0.07 at the
   start of the ramp), because every move blinds Frigate ~2 s (proxy MoveStatus).
5. ID switch: when the tracked object has not been seen for 0.8 s and another
   person is present, it is adopted (upstream ignores it for max_disappeared, 5 s).
   The upstream reacquire test (IoU < 0.2) also adopts when the lost target was near.
6. Chase: if the tracked near target is lost (unseen 1 s) at a side edge, or
   moving outward near one, one maximum pan toward that side is made.

Decisions are logged at INFO: `docker logs frigate 2>&1 | grep close-range`.

## Rollback
Remove the volume line from your Frigate `docker-compose.yml` and run `docker compose up -d`.
