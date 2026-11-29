#!/usr/bin/env python3
"""INC-8 (ADAAAA-4484) deployed-pipeline soccer drive.

Re-drives the INC-5 labeled soccer eval clips through the DEPLOYED perceive +
decide pipeline and emits an OutboundEvents trace that `metrics_runner.py` can
score against the $6 acceptance bars.

Why this exists: the INC-7 drive (de9af11) POSTed raw frames to /app/analyze
with NO gameHint, so perceive's sport-agnostic tracker emitted the generic
shooter label KILL for every soccer moment and the GOAL classification path
(sport_specific_event_type, ADAAAA-4193) never activated -> recall 0%. This
driver is the INC-7 one with the fix applied: it delivers gameHint='soccer'
(and preferLabels) on every /analyze, so perceive activates the closed
vocabulary and classifies the strike as GOAL, and it routes each GOAL/MOVE
candidate to the Gemma decide /highlight contract for the HighlightDecision.

Run on the GPU box (gpu-box) next to the deployed containers:

    python3 evals/drive_inc8.py \
        --manifest evals/label-manifest.json \
        --perceive http://127.0.0.1:8080 \
        --decide   http://127.0.0.1:9090 \
        --game-hint soccer \
        --out evals/inc8-trace.json

(clips should be reachable from the box at the path in the manifest's
`source` after the `host:` prefix is stripped; use --clip-root to override.)

Goal-line calibration (INC-10 / ADAAAA-9556): passing a goal line WITHOUT the
frame->field homography it was measured in would grade image pixels as metres,
so the drive refuses rather than measuring a fabricated signal. Supply both, or
neither:

    python3 evals/drive_inc8.py \\
        --manifest evals/label-manifest.json \\
        --homography evals/calib/<clip>.json \\   # row-major 3x3 image->field
        --goal-line '{"axis":"y","position":0.0,"mouthMin":30.34,"mouthMax":37.66}' \\
        --out evals/inc10-trace.json

The calibration file may also carry the goal line (`{"homography": [...],
"goalLine": {...}}`), in which case `--goal-line` is not needed. Perceive drops a
bad calibration value silently, so any unreadable/malformed artifact exits
non-zero naming the flag, the path and the fault.

Pure stdlib + `requests`/`urllib`; no runtime deps on the box beyond ffmpeg.
"""
import argparse
import base64
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid


def resolve_clip_path(source: str, clip_root: str | None) -> str:
    """Manifest sources look like 'host:gpu-box:/home/operator/...mp4'.
    Strip 'host:<name>:' if present, else take the path component."""
    path = source
    for tok in ("host:", "gpu-box:"):
        if path.startswith(tok):
            path = path[len(tok):]
    # strip any leading 'host:<anything>:' pattern
    if ":" in path and not path.startswith("/"):
        path = path.split(":", 1)[1]
    if clip_root and not os.path.isabs(path):
        path = os.path.join(clip_root, path)
    return path


def extract_frames(clip_path: str, fps: float, start_s: float, end_s: float, workdir: str):
    """ffmpeg -> one JPEG per second in [start_s, end_s] at `fps`. Yields
    (index, timestamp, base64-jpeg)."""
    outpat = os.path.join(workdir, "f_%03d.jpg")
    dur = max(0.0, end_s - start_s)
    cmd = [
        "ffmpeg", "-v", "error", "-ss", f"{start_s:.3f}",
        "-i", clip_path, "-t", f"{dur:.3f}",
        "-vf", f"fps={fps}", "-q:v", "3", "-frames:v", "300",
        "-y", outpat,
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    frames = sorted(f for f in os.listdir(workdir) if f.startswith("f_") and f.endswith(".jpg"))
    out = []
    for i, fn in enumerate(frames):
        with open(os.path.join(workdir, fn), "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode()
        out.append((i, start_s + (i + 0.5) / fps, b64))
    return out


def http_json(url: str, payload: dict, timeout: float = 60.0,
              headers: dict | None = None) -> dict:
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=hdrs, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# --- per-clip goal-line calibration (INC-10 / ADAAAA-9556) -------------------
# The alpha2 measurement pass must ship a REAL frame->field homography plus the
# goal-line plane it was measured in, or perceive's goal-line classifier grades
# IMAGE PIXELS as METRES (ADAAAA-9544 refuses that internally, but the run then
# reports an all-absent `ballOutcome` column that reads as "no goals scored").
#
# The field names are NOT invented here: they are the deployed contract. The
# server sends `GoalLineCalibration` (`services/server/src/analyzer.ts`) on every
# /analyze, and perceive parses exactly `homography` (row-major 3x3 image->field,
# 9 numbers) + `goalLine` ({axis, position, mouthMin, mouthMax}, field metres)
# into `_apply_calibration` (`services/perceive/app/__init__.py`). The decide leg
# consumes the calibration DERIVED attestation instead: `evidence.goalCrossed` /
# `evidence.ballOutcome` (`services/decide/app/__init__.py`, `Evidence`), which is
# what the server folds into the window evidence it sends to /highlight.
#
# Refuse loudly, never silently: perceive IGNORES a bad calibration value (keeps
# the prior session calibration, logs a warning), so a malformed file on the box
# would silently produce a calibration-free run. Everything below fails the run
# non-zero, naming the flag, the path and the fault, BEFORE the pipeline is
# touched.

GOAL_LINE_AXES = ("x", "y")


class CalibrationError(Exception):
    """A calibration the operator asked for cannot be used. Never swallowed."""


def _det3(m: list[float]) -> float:
    """Determinant of a row-major 3x3 (stdlib only — this driver has no numpy)."""
    a, b, c, d, e, f, g, h, i = m
    return a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)


def _read_json_doc(spec: str, flag: str):
    """Parse `spec` as an inline JSON document, else as a path to a JSON file."""
    text = spec.strip()
    if text[:1] in ("{", "["):
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise CalibrationError(
                f"{flag} is neither valid inline JSON nor an existing file: {e}") from e
    try:
        with open(spec) as fh:
            raw = fh.read()
    except OSError as e:
        raise CalibrationError(f"cannot read {flag} {spec}: {e}") from e
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise CalibrationError(f"{flag} {spec} is not valid JSON: {e}") from e


def _num(value, key: str, source: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationError(f"{source}: '{key}' must be a number, got {value!r}")
    f = float(value)
    if not math.isfinite(f):
        raise CalibrationError(f"{source}: '{key}' must be finite, got {value!r}")
    return f


def _homography_matrix(doc, source: str) -> list[float]:
    """Flatten the document to the row-major 9 numbers perceive reshapes with
    `np.asarray(homography, dtype=float).reshape(3, 3)`."""
    h = doc
    if isinstance(h, dict):
        if "homography" not in h:
            raise CalibrationError(
                f"--homography {source} has no 'homography' key (expected a 9-number "
                f"list, a 3x3 array, or an object carrying 'homography')")
        h = h["homography"]
    if isinstance(h, list) and len(h) == 3 and all(isinstance(r, list) for r in h):
        h = [v for row in h for v in row]
    if not isinstance(h, list) or len(h) != 9:
        got = f"{len(h)} values" if isinstance(h, list) else type(h).__name__
        raise CalibrationError(
            f"--homography {source} must carry a row-major 3x3 image->field homography "
            f"(9 numbers); got {got}")
    out = [_num(v, f"homography[{i}]", source) for i, v in enumerate(h)]
    det = _det3(out)
    if abs(det) < 1e-12:
        raise CalibrationError(
            f"--homography {source} is singular (det={det:.3g}): it maps every image "
            f"point onto one line, so field positions — and any goal line graded "
            f"against them — are meaningless")
    return out


def _goal_line_spec(doc, source: str) -> dict:
    """Validate a goal-line plane spec -> the dict perceive's GoalLineSpec reads.

    Perceive's `GoalLineSpec.from_dict` returns None (drop the spec entirely, keep
    the prior/none) on a bad axis or a non-numeric value, so a typo would grade NO
    goal line at all. Refuse it here instead.
    """
    if not isinstance(doc, dict):
        raise CalibrationError(
            f"{source} must be a JSON object {{axis, position, mouthMin, mouthMax}}, "
            f"got {type(doc).__name__}")
    axis = doc.get("axis")
    if not isinstance(axis, str) or axis.lower() not in GOAL_LINE_AXES:
        raise CalibrationError(
            f"{source}: 'axis' must be 'x' or 'y' (the FIELD axis the goal line is "
            f"perpendicular to — the goal line is coordinate[axis] == position); "
            f"got {axis!r}")
    if "position" not in doc:
        raise CalibrationError(
            f"{source}: 'position' (the goal-line coordinate in field metres) is required")
    spec = {"axis": axis.lower(), "position": _num(doc["position"], "position", source)}
    for key in ("mouthMin", "mouthMax"):
        if doc.get(key) is not None:
            spec[key] = _num(doc[key], key, source)
    if "mouthMin" in spec and "mouthMax" in spec and spec["mouthMax"] < spec["mouthMin"]:
        raise CalibrationError(
            f"{source}: mouthMax ({spec['mouthMax']}) is below mouthMin "
            f"({spec['mouthMin']}) — the goal mouth would be empty")
    return spec


def build_calibration(homography_path: str | None, goal_line_spec: str | None):
    """Build the /analyze calibration payload from the CLI flags.

    Returns None when neither flag is set (an uncalibrated run is legal and stays
    byte-identical to the pre-INC-10 wire). Raises CalibrationError — never
    returns a partially-valid calibration, never prints and carries on — when a
    goal line is asked for without its homography, or when either artifact cannot
    be read/parsed/validated.
    """
    if homography_path is None:
        if goal_line_spec is not None:
            raise CalibrationError(
                "--goal-line was set but no --homography was given. A goal line "
                "without the frame->field homography it was measured in grades "
                "PIXELS as METRES, which is exactly the fabricated-signal failure "
                "the goal-line guard exists to prevent. Pass --homography PATH "
                "(row-major 3x3 image->field homography, 9 numbers).")
        return None

    doc = _read_json_doc(homography_path, "--homography")
    calibration: dict = {"homography": _homography_matrix(doc, homography_path)}
    # One artifact per camera: the calibration FILE may carry the goal line too.
    inline_goal = doc.get("goalLine") if isinstance(doc, dict) else None
    if goal_line_spec is not None:
        if inline_goal is not None:
            raise CalibrationError(
                f"ambiguous goal line: {homography_path} already carries 'goalLine' "
                f"and --goal-line was also given; keep exactly one source")
        calibration["goalLine"] = _goal_line_spec(
            _read_json_doc(goal_line_spec, "--goal-line"), f"--goal-line {goal_line_spec}")
    elif inline_goal is not None:
        calibration["goalLine"] = _goal_line_spec(inline_goal, f"{homography_path}:goalLine")
    return calibration


def analyze_frame(perceive: str, sid: str, seq: int, ts: float, b64: str,
                  game_hint: str, prefer: list[str], latent: list[float],
                  calibration: dict | None = None):
    """POST one frame to perceive /app/analyze. Returns (candidate_dict|None,
    obs) where `obs` is the full observation (tracks with bboxes/kind plus raw
    detections) — the honest source for the cheap celebration-discriminator
    signals the deployed live pipeline forwards to decide. Appends the
    wall-clock round-trip to `latent`. perceive binds a session per stream and
    requires X-Session-Id on every /analyze.

    `calibration` is the per-clip goal-line calibration (homography + goalLine),
    spread onto the SAME body keys the server path sends on every /analyze, so a
    fresh session inherits it on its first frame. None => no keys => the body is
    byte-identical to the pre-INC-10 wire.
    """
    body = {"seq": seq, "timestamp": ts, "image": b64, "gameHint": game_hint, "preferLabels": prefer}
    if calibration:
        body.update(calibration)
    t0 = time.monotonic()
    try:
        resp = http_json(f"{perceive}/app/analyze", body, timeout=120.0,
                         headers={"X-Session-Id": sid})
    finally:
        latent.append(time.monotonic() - t0)
    obs = resp.get("observation") or {}
    return resp.get("candidate"), obs


# --- honest people-reaction evidence (INC-9 / ADAAAA-4496) -------------------
# The deployed live pipeline feeds crowd/audience reaction context into the
# decide() stage via buildReactionEvidence (services/server/src/analyzer.ts).
# The INC-8 eval drive sent none, so Gemma could not tell a real goal (crowd
# erupts) from warm-up (quiet): soc-goal-01 was rejected on every anchor frame
# and precision fell because warm-up/off-target GOAL candidates were accepted
# without reaction context. Here we derive the SAME reaction dimension honestly
# from the clip's real audio — a sudden loudness increase around the candidate
# is the crowd-energy proxy. We NEVER feed ground-truth labels or
# manifest.reaction as pipeline input; only the clip's own audio is used.

_MEAN_VOL_RE = re.compile(rb"mean_volume:\s*(-?\d+(?:\.\d+)?)")


def _mean_volume_db(clip_path: str, start_s: float, len_s: float) -> float | None:
    """Return the mean loudness (dB) of [start_s, start_s+len_s] via ffmpeg
    volumedetect, or None when the clip has no decodable audio stream."""
    start_s = max(0.0, start_s)
    cmd = [
        "ffmpeg", "-hide_banner", "-ss", f"{start_s:.3f}", "-t", f"{len_s:.3f}",
        "-i", clip_path, "-af", "volumedetect", "-f", "null", "-",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=30)
    except Exception:
        return None
    m = _MEAN_VOL_RE.search(r.stderr or b"")
    if not m:
        return None
    try:
        return float(m.group(1))
    except (TypeError, ValueError):
        return None


def clip_duration_s(clip_path: str) -> float:
    """Best-effort total duration (s) via ffprobe; 0.0 on any failure so callers
    can gracefully skip reaction extraction for unreadable clips."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", clip_path],
            capture_output=True, timeout=20,
        )
        return float(r.stdout.decode().strip()) if r.stdout.strip() else 0.0
    except Exception:
        return 0.0


def crowd_energy_from_audio(clip_path: str, ts: float,
                            pre_win_s: float = 2.0, reac_win_s: float = 2.0):
    """Compute an honest crowd-energy proxy (0..1) + audioKind from the clip's
    real audio around candidate time `ts`.

    Baseline = mean loudness of [ts-pre_win_s, ts]; reaction = mean loudness of
    [ts, ts+reac_win_s]. A sudden rise in the reaction window (linear amplitude)
    scaled by the reaction window's absolute loudness is the crowd-energy proxy:
    real goals erupt (both loud + rising), warm-up/off-target stay flat and
    quiet. Returns (crowdEnergy, audioKind) with audioKind in
    {"burst","swell",""} ; ("", 0.0) means no usable audio / no reaction.

    Pure measurement of the clip — never consumes ground-truth reaction labels.
    """
    if not clip_path or not os.path.exists(clip_path):
        return 0.0, ""
    dur = clip_duration_s(clip_path)
    base_start = max(0.0, ts - pre_win_s)
    reac_start = min(ts, dur) if dur > 0 else ts
    # Clamp the reaction window into the clip so a candidate near the very end
    # still measures a (possibly short) rise rather than empty audio.
    if dur > 0 and reac_start + reac_win_s > dur:
        reac_win_s = max(0.5, dur - reac_start)
    base_db = _mean_volume_db(clip_path, base_start, pre_win_s)
    reac_db = _mean_volume_db(clip_path, reac_start, reac_win_s)
    if base_db is None or reac_db is None:
        return 0.0, ""
    # dB -> linear amplitude (0..1 for normalized PCM, but ratio is what matters).
    base_amp = 10.0 ** (base_db / 20.0)
    reac_amp = 10.0 ** (reac_db / 20.0)
    rise = (reac_amp - base_amp) / max(base_amp, 1e-9) if base_amp > 1e-9 else 0.0
    suddenness = max(0.0, min(rise / 3.0, 1.0))  # ~3x louder window => 1.0
    # Absolute-loudness gate: a rise on top of silence (no crowd at all) is less
    # meaningful than a rise on an already-audible crowd. mean_volume typically
    # ranges ~ -50..-8 dB; map to 0..1.
    loudness = max(0.0, min((reac_db + 52.0) / 40.0, 1.0))
    ce = round(suddenness * loudness, 3)
    if ce >= 0.55:
        kind = "burst"
    elif ce >= 0.18:
        kind = "swell"
    else:
        kind = ""
    return ce, kind


# --- celebration discriminator (INC-9 precision / ADAAAA-4496) --------------
# The 2fps INC-9 re-run still failed precision (60% < 70%) because the only
# reaction signal available to Gemma was raw humansInMotion (~2-3 tracks on BOTH
# positives and negatives) plus a crowd-energy proxy that is ~0 on these clips
# (most are broadcast captures with no separable loudness burst; several are
# audio-less). Gemma therefore accepted any in-zone strike as GOAL. Here we
# replace the crude motion count with two HONEST spatial signals computed from
# perceive's own detections (never ground-truth labels/manifest.reaction):
#   * ballInGoalMouth  - is the detected ball's center inside the goal-mouth
#                        region? A real goal puts the ball in/near the mouth;
#                        off-target/warm-up keep it in midfield/centre-circle.
#   * celebrationCluster - how many player detections are clustered together
#                        in the goal-mouth region (a celebration pile)? A real
#                        goal crowds players at the goal; warm-up/off-target
#                        spread them (or huddle at centre-circle, not the goal).
GOAL_MOUTH_REGIONS = [(0.00, 0.12, 0.30, 0.90), (0.70, 0.12, 1.00, 0.90)]
CLUSTER_RADIUS = 0.12   # normalized; a celebration pile packs players tightly
PLAYER_MIN_AREA = 0.004  # drop ball-sized boxes from the player cluster


def _norm_center(b: list) -> tuple[float, float]:
    return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)


def _in_goal_region(cx: float, cy: float) -> bool:
    return any(x1 <= cx <= x2 and y1 <= cy <= y2
               for x1, y1, x2, y2 in GOAL_MOUTH_REGIONS)


def _obs_ball_bbox(obs: dict) -> list | None:
    """Bbox of the ball detection from the observation (raw objects preferred,
    ball-kind track as fallback), or None when no ball is detected."""
    for o in obs.get("objects") or []:
        label = (o.get("label") or "").lower()
        if "ball" in label:
            b = o.get("bbox")
            if b and len(b) == 4:
                return b
    for t in obs.get("tracks") or []:
        if (t.get("kind") or "") == "ball":
            b = t.get("bbox")
            if b and len(b) == 4:
                return b
    return None


def ball_in_goal_mouth(obs: dict) -> bool:
    b = _obs_ball_bbox(obs)
    if not b:
        return False
    cx, cy = _norm_center(b)
    return _in_goal_region(cx, cy)


def _player_centers_in_goal_region(obs: dict) -> list[tuple[float, float]]:
    """Centers of all player detections in the goal-mouth region, from the raw
    per-frame detections (`objects`, the FULL detection set) preferred over the
    slot-limited `tracks` (the tracker keeps only ~2 slots, so a celebration pile
    of many players is invisible in tracks). Excludes ball/tiny boxes. Honest:
    derived purely from perceive's detections, never ground-truth labels."""
    players = []
    objs = obs.get("objects") or []
    for o in objs:
        label = (o.get("label") or "").lower()
        if "ball" in label:
            continue
        b = o.get("bbox")
        if not b or len(b) != 4:
            continue
        x1, y1, x2, y2 = (float(v) for v in b)
        if (x2 - x1) * (y2 - y1) < PLAYER_MIN_AREA:
            continue
        cx, cy = _norm_center([x1, y1, x2, y2])
        if _in_goal_region(cx, cy):
            players.append((cx, cy))
    if players:
        return players
    # Fallback: no raw detections -> use the slot-limited tracks so the signal
    # is never entirely empty on a stub/observation-only path.
    for t in obs.get("tracks") or []:
        if (t.get("kind") or "") == "ball":
            continue
        if (t.get("label") or "").lower() == "ball":
            continue
        b = t.get("bbox")
        if not b or len(b) != 4:
            continue
        x1, y1, x2, y2 = (float(v) for v in b)
        if (x2 - x1) * (y2 - y1) < PLAYER_MIN_AREA:
            continue
        cx, cy = _norm_center([x1, y1, x2, y2])
        if _in_goal_region(cx, cy):
            players.append((cx, cy))
    return players


def celebration_cluster(obs: dict) -> int:
    """Max count of player detections (excl. ball, excl. ball-sized boxes) whose
    centers are inside the goal-mouth region AND mutually within CLUSTER_RADIUS.
    0 = no celebration pile at the goal; >=2 = a genuine group pile/huddle."""
    players = _player_centers_in_goal_region(obs)
    if not players:
        return 0
    best = 1
    for i, (ax, ay) in enumerate(players):
        c = 1
        for j, (bx, by) in enumerate(players):
            if i == j:
                continue
            if (ax - bx) ** 2 + (ay - by) ** 2 <= CLUSTER_RADIUS ** 2:
                c += 1
        best = max(best, c)
    return best


def decide(decide_url: str, sid: str, cand: dict, game_hint: str,
           image_b64: str, reaction: dict | None = None,
           frame_window: list[str] | None = None,
           calibration: dict | None = None,
           goal_evidence: dict | None = None) -> dict:
    """POST a candidate to decide /highlight (Gemma). Returns the decision dict.

    `reaction` is the honest people-reaction evidence (crowdEnergy / audioKind
    from the clip's real audio) plus the ball velocity/possession the deployed
    pipeline carries on the candidate. It is folded into `evidence.reaction`
    exactly like buildReactionEvidence does for the deployed live pipeline, so
    Gemma weighs the INC-4 people-reaction dimension it already prompts for.

    `frame_window` is an honest temporal SEQUENCE of base64 JPEGs (the clip's
    own frames from the candidate moment onward). The deployed decide feed_gemma
    prompt reasons across this frame sequence ("reason across the frame
    sequence: motion, position, ball/foot/player location") so Gemma can
    SEE the ball cross the line / net ripple / celebration instead of
    hallucinating a goal from a single ambiguous off-target/warm-up still.
    Sent as `frames` (list of {role, base64}), the first-class temporal input.
    Never ground-truth labels — only the clip's own frames.

    INC-10 (ADAAAA-9556): `goal_evidence` is the observation's own
    `evidence.goalCrossed` / `evidence.ballOutcome` — the calibration-derived
    attestation perceive emits once it holds a real homography + goal line. Folded
    into `evidence` exactly like the server folds a window's seeds, because those
    are the fields decide's Evidence model hard-gates on. `calibration` rides
    along as provenance (which calibration graded this call); decide's
    HighlightRequest ignores unknown top-level keys, so it never 422s. Both
    absent => the payload is byte-identical to the pre-INC-10 wire.
    """
    evidence = {"trackCount": 1, "maxVelocity": 0.0, "ocrHits": 0}
    if isinstance(goal_evidence, dict):
        for key in ("goalCrossed", "ballOutcome"):
            if goal_evidence.get(key) is not None:
                evidence[key] = goal_evidence[key]
    r = dict(reaction or {})
    # Forward the candidate's honest INC-2b ball signal (shot signature) the
    # same way buildReactionEvidence does for the live pipeline — never
    # ground-truth labels, only what perceive actually detected.
    if cand.get("ballVelocity"):
        v = cand["ballVelocity"]
        try:
            r["ballSpeedMps"] = float(v.get("speedMps") or 0.0)
        except (TypeError, ValueError):
            r["ballSpeedMps"] = 0.0
    if cand.get("ballPossession"):
        r["ballPossessionId"] = cand["ballPossession"].get("possessingPlayerId", "")
    if r:
        evidence["reaction"] = r
    payload = {
        "sessionId": sid,
        "eventType": cand["eventType"],
        "timestamp": cand["timestamp"],
        "gameHint": game_hint,
        "evidence": evidence,
        "images": [{"role": "full", "base64": image_b64}],
        # Temporal frame window (honest clip frames from the candidate moment)
        # so Gemma reasons across the SEQUENCE, not a single ambiguous still.
        "frames": [{"role": "full", "base64": b} for b in (frame_window or [])],
        "reasoningEffort": "none",
    }
    if calibration:
        # Provenance: which calibration graded this call's geometry. decide's
        # HighlightRequest is extra="ignore", so this is inert but recorded.
        payload["calibration"] = calibration
    try:
        d = http_json(f"{decide_url}/highlight", payload, timeout=120.0)
        return d
    except Exception as e:  # Gemma unavailable -> score as non-highlight, note it
        return {"isHighlight": False, "score": 0.0, "eventType": cand["eventType"],
                "reason": f"decide transport error: {e}"}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", default="evals/label-manifest.json")
    ap.add_argument("--perceive", default=os.environ.get("PERCEIVE_URL", "http://127.0.0.1:8080"))
    ap.add_argument("--decide", default=os.environ.get("DECIDE_URL", "http://127.0.0.1:9090"))
    ap.add_argument("--game-hint", default="soccer")
    ap.add_argument("--prefer-labels", default="player,soccer ball,goal")
    ap.add_argument("--fps", type=float, default=1.0)
    ap.add_argument("--clip-root", default=None, help="override dir for clip files")
    ap.add_argument("--dry-run", action="store_true", help="extract frames only; do not POST")
    ap.add_argument("--out", default="evals/inc8-trace.json")
    ap.add_argument("--latency-out", default=None)
    ap.add_argument("--decide-frames", type=int, default=3,
                    help="temporal frames from the candidate moment sent to decide "
                         "(honest, in-scope INC-9 precision fix; 0 disables)")
    # INC-10 per-clip goal-line calibration (ADAAAA-9556). Both default to None:
    # an uncalibrated run is legal and stays byte-identical to the old wire. A
    # goal line WITHOUT its homography is refused, never graded in pixels.
    ap.add_argument("--homography", default=None,
                    help="path to a JSON calibration: row-major 3x3 image->field "
                         "homography (9 numbers), a 3x3 nested array, or an object "
                         "{homography, goalLine}. Sent on every /analyze as "
                         "`homography` (+ `goalLine`), the deployed perceive contract")
    ap.add_argument("--goal-line", default=None,
                    help="goal-line plane spec in the calibration's FIELD METRES: inline "
                         "JSON '{\"axis\":\"y\",\"position\":0.0,\"mouthMin\":30.34,"
                         "\"mouthMax\":37.66}' or a path to one. Requires --homography")
    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()

    # Refuse loudly, never silently (INC-10 / ADAAAA-9556). Perceive degrades a
    # bad calibration to "no goal-line signal", which is indistinguishable in the
    # trace from "no goal was scored", so a broken artifact must stop the run
    # here instead of producing a calibration-free measurement.
    try:
        calibration = build_calibration(args.homography, args.goal_line)
    except CalibrationError as exc:
        print(f"drive_inc8: REFUSING to run: {exc}", file=sys.stderr)
        return 2

    with open(args.manifest) as fh:
        manifest = json.load(fh)
    clips = manifest["clips"] if isinstance(manifest, dict) else manifest
    prefer = [s.strip() for s in args.prefer_labels.split(",") if s.strip()]

    events: list[dict] = []
    latent: list[float] = []
    stage_total = 0
    stage_rejected = 0
    tracking = {}

    print(f"INC-8 drive: {len(clips)} clips, gameHint='{args.game_hint}', fps={args.fps}")
    if calibration:
        gl = calibration.get("goalLine")
        plane = (f"goal line {gl['axis']}={gl['position']} m, mouth "
                 f"[{gl.get('mouthMin')}, {gl.get('mouthMax')}] m" if gl
                 else "NO goal line (homography only: field-space velocity, no ballOutcome)")
        print(f"calibration: {plane} <- {args.homography}")
        if not gl:
            print("drive_inc8: WARNING: --homography without --goal-line: perceive emits "
                  "no goalCrossed/ballOutcome, so the goal column will read not_captured",
                  file=sys.stderr)
    warned_image_space = False
    for clip in clips:
        cid = clip["id"]
        mode = clip.get("mode", "live")
        src = resolve_clip_path(clip.get("source", ""), args.clip_root)
        start_s = float(clip.get("startS", 0.0))
        end_s = float(clip.get("endS", 0.0))
        sid = f"inc8-{cid}-{uuid.uuid4().hex[:6]}"
        print(f"  [{mode}] {cid}: {src} [{start_s}-{end_s}s]")
        if not os.path.exists(src):
            print(f"    ! clip missing; skipping")
            continue
        with tempfile.TemporaryDirectory(prefix="inc8_") as td:
            frames = extract_frames(src, args.fps, start_s, end_s, td)
            if args.dry_run:
                print(f"    dry: {len(frames)} frames")
                continue
            cand_obs_by_seq = {}
            for i, ts, b64 in frames:
                cand, obs = analyze_frame(args.perceive, sid, i, ts, b64, args.game_hint,
                                          prefer, latent, calibration)
                if calibration and not warned_image_space:
                    # Perceive keeps the prior session calibration on a bad value,
                    # so a calibration it did not adopt looks exactly like "no goal
                    # scored". Shout once, never silently.
                    bv = (obs.get("evidence") or {}).get("ballVelocity")
                    if isinstance(bv, dict) and bv.get("homography") is False:
                        print("drive_inc8: WARNING: --homography was sent but perceive "
                              "reported image-space ballVelocity (homography=false): the "
                              "served perceive did not adopt the calibration, so goal "
                              "fields (goalCrossed/ballOutcome) will be absent",
                              file=sys.stderr)
                        warned_image_space = True
                if cand is not None:
                    stage_total += 1
                    cand_obs_by_seq[i] = (cand, obs)
                    events.append({"type": "candidate", "clipId": cid,
                                   "eventType": cand["eventType"], "timestamp": cand["timestamp"]})
            if cand_obs_by_seq:
                # route to decide with the anchored frame, feeding honest
                # reaction evidence (INC-9 / ADAAAA-4496): the crowd-energy
                # proxy from the clip's REAL audio + the celebration discriminator
                # computed from perceive's OWN detections (spatial cluster +
                # ball-in-goal-mouth) — never ground-truth reaction labels.
                for i, (cand, obs) in cand_obs_by_seq.items():
                    frame_b64 = frames[i][2] if i < len(frames) else ""
                    # Honest temporal window: the clip's own frames from the
                    # candidate moment (INC-9 precision fix). Sent to decide as
                    # `frames` so Gemma reasons across the SEQUENCE.
                    window = [frames[j][2] for j in range(i, min(i + args.decide_frames, len(frames)))
                              if frames[j][2]]
                    ce, kind = crowd_energy_from_audio(src, cand["timestamp"])
                    n_tracks = len(obs.get("tracks") or [])
                    cluster = celebration_cluster(obs)
                    bigm = ball_in_goal_mouth(obs)
                    reaction = {
                        "crowdEnergy": ce, "audioKind": kind, "humansInMotion": n_tracks,
                        "celebrationCluster": cluster, "ballInGoalMouth": bigm,
                    }
                    dec = decide(args.decide, sid, cand, args.game_hint, frame_b64, reaction,
                                 window, calibration, obs.get("evidence"))
                    events.append({"type": "decision", "clipId": cid, "timestamp": cand["timestamp"] + 2.0,
                                   "decision": dec, "reaction": reaction, "frameWindow": len(window)})
                    if not dec.get("isHighlight"):
                        stage_rejected += 1
                    print(f"    cand={cand['eventType']} @{cand['timestamp']}s frames={len(window)} reaction=ce{ce}/{kind or 'none'} cluster={cluster} ballMouth={int(bigm)} -> decided isHighlight={dec.get('isHighlight')}")

    trace = {
        "events": events,
        "stageA": {"totalCandidates": stage_total, "rejected": stage_rejected},
        "tracking": tracking,
    }
    if calibration:
        # Provenance: which calibration graded every pixel->metre conversion in
        # this trace. metrics_runner reads only its own keys, so this is additive.
        trace["calibration"] = calibration
    with open(args.out, "w") as fh:
        json.dump(trace, fh, indent=2)
    print(f"\nWrote {len(events)} events -> {args.out}")
    if args.latency_out and latent:
        with open(args.latency_out, "w") as fh:
            json.dump({"n": len(latent), "mean": sum(latent) / len(latent),
                       "max": max(latent), "latencies": latent}, fh, indent=2)
        print(f"Wrote latency -> {args.latency_out} (mean {sum(latent)/len(latent):.3f}s, max {max(latent):.3f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
