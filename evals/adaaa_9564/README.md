# ADAAAA-9564 — INC-10 alpha2 step 2: per-clip calibration table

`$0` offline measurement over the 12 soccer clips in `evals/label-manifest.json`.
No served image, no recreate, no deploy, no Livepeer arm, no job row, no GPU.

## What is in here

| file | what |
| --- | --- |
| `calibrate_clips.py` | the measurement tool (numpy only, no cv2): boundary-corner correspondences, one static fit per clip, artifact validator |
| `calibrations.json` | the generated table: 12 clip records, `calibrated = 0`, `uncalibrated = 12`, each with the measured numbers that decided it |

## Method

1. Sample 10 frames across each clip's span at native resolution (ffmpeg).
2. Recover the pitch boundary as robust straight fits to the grass region's
   edge — two touchlines and two goal lines. A pitch corner (touchline x
   goal-line intersection) is a label-free image->field correspondence, in
   corner-origin metres on a 68 x 105 m pitch.
3. Fit **one** static homography over *every* sampled frame's corner
   correspondences with the served estimator
   `services/perceive/app/pitch_homography.py::estimate_homography`
   (`_MIN_POINTS = 4`). The set spans the clip on purpose: a table that only
   fits one timestamp is exactly what ADAAAA-6490 was cancelled for.
4. Grade against the PO floor: `calibrated` only when the correspondence set has
   field spread >= 3 m on **both** axes and mean reprojection residual <= 1.0 m
   over the set. Otherwise `uncalibrated` with the measured reason.
5. A frame contributes correspondences only when the boundary is genuinely
   visible: all four lines fit to <= 4 px rms and none lies on a frame edge. An
   edge is a crop, not a pitch line, and a cropped corner is not a
   correspondence.

## Re-running it

```sh
# from the repo root; --clips-dir points at the directory holding the stored
# clip files named in the manifest's `source` fields
python3 evals/adaaa_9564/calibrate_clips.py \
  --manifest evals/label-manifest.json \
  --clips-dir "$CLIPS_DIR" \
  --frames-per-clip 10 \
  --out evals/adaaa_9564/calibrations.json
```

`ffmpeg` must be on PATH (frame extraction only). The run prints one line per
clip plus `CALIBRATED=k UNCALIBRATED=12-k`; it validates the artifact before
writing it.

Validate an existing artifact (exit 2 on a contract violation):

```sh
python3 evals/adaaa_9564/calibrate_clips.py --validate evals/adaaa_9564/calibrations.json
python3 -m pytest evals/tests/test_calibrations_9564.py -q   # 10 passed
```

## Result at this tip

`calibrated = 0`, `uncalibrated = 12`. No clip yields a label-free 4-point
correspondence set. In 10/12 clips the dominant per-frame failure is the pitch
boundary lying on a frame edge (the broadcast framing crops the pitch's own
corners out of the 1280x720 frame); the grass region reaches a frame edge on
65-83% of rows and 63-100% of columns in those clips, and the other 2 clips fail
one stage earlier (`grass region too small / fragmented`). Worst boundary-line
fit is 143-467 px rms, far past the 4 px bar a pitch line has to clear, so no
touchline x goal-line corner is recoverable and there is no set to fit. Per-clip
numbers are in `calibrations.json` (`measured`, `perFrame`, `reason`).

That is the honest settlement, not a default: a clip marked `calibrated`
without its correspondences and residuals would fabricate the exact artefact
ADAAAA-6490 was cancelled for. See the ticket's closing comment for the
`9546` consequence (no `ballOutcome` column for these clips; `no_shot` is not
reachable without a calibration, because the ADAAAA-9544 guard emits *no*
goal fields rather than a wrong one).
