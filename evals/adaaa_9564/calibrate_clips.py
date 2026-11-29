"""INC-10 alpha2 step 2 (ADAAAA-9564): per-clip goal-line calibration measurement.

Question settled at $0: does a *defensible static* per-clip image->field
homography exist for the 12 soccer clips in ``evals/label-manifest.json``?

Method (served estimator, CPU numpy only, no cv2, no GPU, no deploy):

1. Sample frames across each clip's span (native resolution, ffmpeg).
2. Recover the pitch boundary as robust straight fits to the grass region's
   edge (two touchlines, far goal line, near goal line). A pitch corner is a
   touchline x goal-line intersection; those are the label-free image->field
   correspondences (corner-origin field coords on a 68 x 105 m pitch). A frame
   contributes correspondences only when the boundary is genuinely visible: all
   four lines fit to <= 4 px rms and no line lies on a frame edge (an edge is a
   crop, not a pitch line).
3. Fit ONE static homography over EVERY sampled frame's corner correspondences
   with the served estimator
   ``services/perceive/app/pitch_homography.py::estimate_homography``. A table
   that only fits one timestamp is exactly the fabrication ADAAAA-6490 was
   cancelled for, so the set spans the whole clip: a moving camera shows up
   directly as residual.
4. Grade against the PO floor: ``calibrated`` only when the correspondence set
   has field spread >= 3 m on BOTH axes and mean residual <= 1.0 m. Anything
   else is ``uncalibrated`` with the measured reason (which frames failed, what
   the numbers were).

Nothing is defaulted. Clipped boundaries, a fragmented grass region, a
one-axis correspondence set and a moving camera each produce a measured reason
carrying the numbers that decided it; no clip is silently calibrated.

``validate_calibrations`` is the artifact's contract: every clip record is
either a calibrated record with a 9-number row-major homography, >= 4
correspondences and residuals, or an ``uncalibrated`` record with a measured
reason. A short correspondence set or a non-9 homography raises (CLI: exit 2);
it is never defaulted.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image

# Standard pitch the correspondences are labelled in (corner-origin metres).
PITCH_W_M = 68.0    # X: across the pitch (goal mouth axis)
PITCH_L_M = 105.0   # Y: down the pitch
# Corner order is always TL, TR, BR, BL in image space.
FIELD_CORNERS = [(0.0, 0.0), (PITCH_W_M, 0.0), (PITCH_W_M, PITCH_L_M), (0.0, PITCH_L_M)]

# PO-set grading floor (ticket Work item 3).
MIN_FIELD_SPREAD_M = 3.0
MAX_MEAN_RESIDUAL_M = 1.0
MIN_CORRESPONDENCES = 4          # served estimator's _MIN_POINTS
# A static table must be measured on the clip, not on one frame of it.
MIN_FRAME_COVERAGE = 0.8
# A boundary line fit worse than this is not a pitch line.
MAX_LINE_RMS_PX = 4.0
# Real goal mouth, centred on the cross axis (matches goal_plane.GOAL_MOUTH_WIDTH_M).
GOAL_MOUTH_WIDTH_M = 7.32
GOAL_LINE_SPEC = {
    "axis": "y",
    "position": 0.0,
    "mouthMin": round(PITCH_W_M / 2 - GOAL_MOUTH_WIDTH_M / 2, 2),
    "mouthMax": round(PITCH_W_M / 2 + GOAL_MOUTH_WIDTH_M / 2, 2),
}
RESIDUAL_KEYS = ("mean_px", "max_px", "mean_m", "max_m")
GOAL_LINE_KEYS = ("axis", "position", "mouthMin", "mouthMax")


# --------------------------------------------------------------------------- #
# served estimator
# --------------------------------------------------------------------------- #
def load_estimator(path: str | None = None):
    """Import the served ``estimate_homography`` (never a re-implementation)."""
    if path is None:
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "..", "..", "services", "perceive", "app",
                            "pitch_homography.py")
    path = os.path.abspath(path)
    if not os.path.exists(path):
        raise SystemExit(f"served estimator not found at {path}")
    spec = importlib.util.spec_from_file_location("served_pitch_homography", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load served estimator at {path}")
    mod = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations via sys.modules[cls.__module__]
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    sha = hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]
    return mod, os.path.relpath(path), sha


# --------------------------------------------------------------------------- #
# artifact contract
# --------------------------------------------------------------------------- #
def validate_calibrations(doc: dict, est=None) -> None:
    """Raise ``ValueError`` unless every clip record honours the artifact shape.

    Calibrated records must carry a row-major 9-number homography that the
    served estimator accepts, >= 4 image/field correspondences of matching
    length and a 4-key residual. Uncalibrated records must carry a non-empty
    measured reason and must NOT carry a homography (no silent default, no
    half-calibrated record).
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("clips"), dict):
        raise ValueError("artifact must be an object with a 'clips' object")
    if est is None:
        est, _, _ = load_estimator()
    for clip_id, rec in doc["clips"].items():
        if not isinstance(rec, dict):
            raise ValueError(f"{clip_id}: record must be an object")
        status = rec.get("status")
        if status not in ("calibrated", "uncalibrated"):
            raise ValueError(f"{clip_id}: status must be calibrated|uncalibrated, got {status!r}")
        if status == "uncalibrated":
            reason = rec.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"{clip_id}: uncalibrated record needs a measured reason")
            for forbidden in ("homography", "goalLine"):
                if forbidden in rec:
                    raise ValueError(f"{clip_id}: uncalibrated record must not carry {forbidden}")
            continue
        H = rec.get("homography")
        if not isinstance(H, list) or len(H) != 9 or not all(isinstance(v, (int, float)) for v in H):
            raise ValueError(f"{clip_id}: homography must be exactly 9 numbers row-major "
                             f"(got {len(H) if isinstance(H, list) else type(H).__name__})")
        # The served estimator must accept it as a 3x3.
        mat = np.asarray(H, dtype=float).reshape(3, 3)
        if not np.all(np.isfinite(mat)) or abs(np.linalg.det(mat)) < 1e-12:
            raise ValueError(f"{clip_id}: homography is singular / non-finite")
        gl = rec.get("goalLine")
        if not isinstance(gl, dict) or sorted(gl) != sorted(GOAL_LINE_KEYS):
            raise ValueError(f"{clip_id}: goalLine must carry exactly {list(GOAL_LINE_KEYS)}")
        if gl["axis"] not in ("x", "y"):
            raise ValueError(f"{clip_id}: goalLine.axis must be x|y")
        corr = rec.get("correspondences")
        if not isinstance(corr, dict):
            raise ValueError(f"{clip_id}: calibrated record needs correspondences")
        img, fld = corr.get("image"), corr.get("field")
        if not isinstance(img, list) or not isinstance(fld, list):
            raise ValueError(f"{clip_id}: correspondences need image and field arrays")
        if len(img) != len(fld) or len(img) < MIN_CORRESPONDENCES:
            raise ValueError(f"{clip_id}: need >= {MIN_CORRESPONDENCES} correspondences "
                             f"with matching image/field length (got {len(img)}/{len(fld)})")
        for pt in img:
            if not isinstance(pt, list) or len(pt) != 2:
                raise ValueError(f"{clip_id}: every image correspondence must be [u, v]")
        for pt in fld:
            if not isinstance(pt, list) or len(pt) != 2:
                raise ValueError(f"{clip_id}: every field correspondence must be [x, y]")
        res = rec.get("residual")
        if not isinstance(res, dict) or sorted(res) != sorted(RESIDUAL_KEYS):
            raise ValueError(f"{clip_id}: residual must carry exactly {list(RESIDUAL_KEYS)}")
        cond = rec.get("conditioning")
        spread = (cond or {}).get("fieldSpreadM") if isinstance(cond, dict) else None
        if not isinstance(spread, list) or len(spread) != 2:
            raise ValueError(f"{clip_id}: conditioning.fieldSpreadM must be [dx, dy]")
        # Re-derive the reprojection residual from the emitted numbers: a record
        # whose residual does not match its own correspondences is fabrication.
        proj = est.project_points(mat, np.asarray(img, dtype=float))
        err = np.linalg.norm(proj - np.asarray(fld, dtype=float), axis=1)
        if abs(float(err.mean()) - float(res["mean_m"])) > 0.05:
            raise ValueError(f"{clip_id}: residual.mean_m {res['mean_m']} does not match the "
                             f"correspondence set ({float(err.mean()):.3f})")


# --------------------------------------------------------------------------- #
# image geometry
# --------------------------------------------------------------------------- #
def grass_mask(rgb: np.ndarray) -> np.ndarray:
    """Sat/ratio test for pitch grass (robust enough for broadcast frames)."""
    a = rgb.astype(np.int32)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx = a.max(axis=2)
    mn = a.min(axis=2)
    return (g > r * 1.06) & (g > b * 1.03) & (g > 40) & ((mx - mn) > 16)


def box_mean(mask: np.ndarray, k: int = 5) -> np.ndarray:
    """Mean of a k x k box, via an integral image (no scipy)."""
    m = mask.astype(np.float64)
    h, w = m.shape
    ii = np.zeros((h + 1, w + 1))
    ii[1:, 1:] = np.cumsum(np.cumsum(m, axis=0), axis=1)
    r = k // 2
    y0 = np.clip(np.arange(h) - r, 0, h - 1)
    y1 = np.clip(np.arange(h) + r + 1, 0, h)
    x0 = np.clip(np.arange(w) - r, 0, w - 1)
    x1 = np.clip(np.arange(w) + r + 1, 0, w)
    tot = ii[y1][:, x1] - ii[y0][:, x1] - ii[y1][:, x0] + ii[y0][:, x0]
    area = (y1 - y0)[:, None] * (x1 - x0)[None, :]
    return tot / area


def _robust_line_fit(t: np.ndarray, s: np.ndarray) -> tuple[float, float, float] | None:
    """Fit s = a*t + b robustly; return (a, b, rms) or None when degenerate."""
    if len(t) < 20:
        return None
    a, b = np.polyfit(t, s, 1)
    for _ in range(4):
        res = np.abs(s - (a * t + b))
        keep = res <= max(2.0, np.median(res) * 2.5)
        if keep.sum() < 20:
            return None
        a, b = np.polyfit(t[keep], s[keep], 1)
    res = s - (a * t + b)
    return float(a), float(b), float(np.sqrt(np.mean(res ** 2)))


def _longest_run(row: np.ndarray, min_len: int) -> tuple[int, int] | None:
    if not row.any():
        return None
    edges = np.diff(np.concatenate(([0], row.astype(np.int8), [0])))
    starts = np.where(edges == 1)[0]
    stops = np.where(edges == -1)[0]
    lens = stops - starts
    i = int(np.argmax(lens))
    if lens[i] < min_len:
        return None
    return int(starts[i]), int(stops[i])


def pitch_quad(rgb: np.ndarray) -> dict:
    """Four pitch corners from the grass region's boundary lines, or a reason.

    Returns ``{"corners": [TL, TR, BR, BL]}`` only for a boundary that is
    genuinely visible; otherwise ``{"status": <measured reason>}`` plus the
    measured diagnostics that produced it.
    """
    h, w = rgb.shape[:2]
    mask = box_mean(grass_mask(rgb), 5) >= 0.85
    min_run_h = max(40, int(0.10 * w))
    min_run_v = max(40, int(0.10 * h))

    rows, lefts, rights, edge_rows = [], [], [], 0
    for y in range(h):
        run = _longest_run(mask[y], min_run_h)
        if run is None:
            continue
        rows.append(y)
        lefts.append(float(run[0]))
        rights.append(float(run[1]))
        if run[0] <= 1 or run[1] >= w - 2:
            edge_rows += 1
    if len(rows) < int(0.25 * h):
        return {"status": "grass region too small / fragmented (no long horizontal run)",
                "edge_crop_rows": None}
    rows = np.asarray(rows, float)
    lefts = np.asarray(lefts, float)
    rights = np.asarray(rights, float)
    mid = (rows > rows.min() + 0.15 * np.ptp(rows)) & (rows < rows.min() + 0.85 * np.ptp(rows))
    fl = _robust_line_fit(rows[mid], lefts[mid])
    fr = _robust_line_fit(rows[mid], rights[mid])
    if fl is None or fr is None:
        return {"status": "touchline fits degenerate", "edge_crop_rows": None}

    cols, tops, bots, edge_cols = [], [], [], 0
    for x in range(w):
        run = _longest_run(mask[:, x], min_run_v)
        if run is None:
            continue
        cols.append(x)
        tops.append(float(run[0]))
        bots.append(float(run[1]))
        if run[0] <= 1 or run[1] >= h - 2:
            edge_cols += 1
    if len(cols) < int(0.25 * w):
        return {"status": "grass columns too few (no long vertical run)",
                "edge_crop_rows": None}
    cols = np.asarray(cols, float)
    tops = np.asarray(tops, float)
    bots = np.asarray(bots, float)
    midc = (cols > cols.min() + 0.15 * np.ptp(cols)) & (cols < cols.min() + 0.85 * np.ptp(cols))
    ft = _robust_line_fit(cols[midc], tops[midc])
    fb = _robust_line_fit(cols[midc], bots[midc])
    if ft is None or fb is None:
        return {"status": "goal-line fits degenerate", "edge_crop_rows": None}

    diag = {
        "touchline_span_px": float(np.median(rights - lefts)),
        "line_rms_px": {n: round(f[2], 2) for n, f in
                        (("left", fl), ("right", fr), ("top", ft), ("bottom", fb))},
        "edge_crop_rows": round(edge_rows / len(rows), 3),
        "edge_crop_cols": round(edge_cols / len(cols), 3),
    }
    if np.median(tops) <= 2.0:
        return {"status": "far pitch edge lies on the top frame edge (boundary clipped)", **diag}
    if np.median(bots) >= h - 3.0:
        return {"status": "near pitch edge lies on the bottom frame edge (boundary clipped)", **diag}
    worst = max(fl[2], fr[2], ft[2], fb[2])
    if worst > MAX_LINE_RMS_PX:
        return {"status": f"boundary line fit rms {worst:.1f}px > {MAX_LINE_RMS_PX:.0f}px "
                          f"(grass region clipped by the frame or fragmented)", **diag}

    def inter(line_x, line_y):
        a1, b1, _ = line_x
        a2, b2, _ = line_y
        den = 1.0 - a1 * a2
        if abs(den) < 1e-6:
            return None
        x = (a1 * b2 + b1) / den
        return (float(x), float(a2 * x + b2))

    corners = [inter(fl, ft), inter(fr, ft), inter(fr, fb), inter(fl, fb)]
    if any(c is None for c in corners):
        return {"status": "corner intersection degenerate", **diag}
    m = 2.0
    if any(not (-m <= x <= w + m and -m <= y <= h + m) for x, y in corners):
        return {"status": "a pitch corner falls outside the frame", **diag}
    area = abs(_poly_area(corners))
    if area < 0.10 * w * h:
        return {"status": f"pitch quad too small ({area / (w * h):.3f} of frame)", **diag}
    if not _is_convex(corners):
        return {"status": "boundary lines do not form a convex quad", **diag}
    return {"corners": corners, "line_rms_px": diag["line_rms_px"],
            "touchline_span_px": diag["touchline_span_px"],
            "edge_crop_rows": diag["edge_crop_rows"],
            "edge_crop_cols": diag["edge_crop_cols"],
            "area_frac": round(area / (w * h), 4)}


def _poly_area(pts) -> float:
    a = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        a += x1 * y2 - x2 * y1
    return a / 2.0


def _is_convex(pts) -> bool:
    signs = []
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        x3, y3 = pts[(i + 2) % n]
        signs.append((x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2))
    return all(s > 0 for s in signs) or all(s < 0 for s in signs)


# --------------------------------------------------------------------------- #
# frames
# --------------------------------------------------------------------------- #
def extract_frame(clip: str, ts: float, out_png: str) -> bool:
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{ts:.3f}", "-i", clip,
           "-frames:v", "1", out_png]
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode == 0 and os.path.exists(out_png) and os.path.getsize(out_png) > 0


def sample_times(start: float, end: float, k: int) -> list[float]:
    lo, hi = start + 0.5, end - 0.5
    if hi <= lo:
        return [start]
    if k <= 1:
        return [lo]
    return [lo + i * (hi - lo) / (k - 1) for i in range(k)]


# --------------------------------------------------------------------------- #
# per-clip measurement
# --------------------------------------------------------------------------- #
def _dominant_failure(per_frame: list[dict]) -> tuple[str, int]:
    counts: dict[str, int] = {}
    for e in per_frame:
        s = e.get("status")
        if s:
            counts[s] = counts.get(s, 0) + 1
    if not counts:
        return ("", 0)
    worst = max(counts.items(), key=lambda kv: kv[1])
    return worst


def measure_clip(clip: str, start: float, end: float, k: int, est) -> dict:
    times = sample_times(start, end, k)
    tmpdir = tempfile.mkdtemp(prefix="cal9564_")
    per_frame = []
    image_pts, field_pts, point_ts = [], [], []

    for ts in times:
        png = os.path.join(tmpdir, f"f_{ts:.2f}.png")
        entry: dict = {"t": round(ts, 2)}
        if not extract_frame(clip, ts, png):
            entry["status"] = "frame extraction failed"
            per_frame.append(entry)
            continue
        rgb = np.asarray(Image.open(png).convert("RGB"))
        quad = pitch_quad(rgb)
        if "corners" not in quad:
            entry["status"] = quad.get("status", "no pitch quad")
            for kk in ("line_rms_px", "edge_crop_rows", "edge_crop_cols"):
                if quad.get(kk) is not None:
                    entry[kk] = quad[kk]
            per_frame.append(entry)
            continue
        entry.update({kk: quad[kk] for kk in ("corners", "line_rms_px", "edge_crop_rows",
                                              "edge_crop_cols", "area_frac")})
        for pt, fpt in zip(quad["corners"], FIELD_CORNERS):
            image_pts.append(pt)
            field_pts.append(fpt)
            point_ts.append(ts)
        per_frame.append(entry)
        os.remove(png)

    n_frames = len(times)
    n_ok = sum(1 for e in per_frame if "corners" in e)
    rms_values = [v for e in per_frame for v in (e.get("line_rms_px") or {}).values()]
    crop_rows = [e["edge_crop_rows"] for e in per_frame if e.get("edge_crop_rows") is not None]
    crop_cols = [e["edge_crop_cols"] for e in per_frame if e.get("edge_crop_cols") is not None]
    dominant, dominant_n = _dominant_failure(per_frame)
    result: dict = {
        "status": None,
        "framesSampled": n_frames,
        "framesWithPitchQuad": n_ok,
        "coverage": round(n_ok / n_frames, 3) if n_frames else 0.0,
        "measured": {
            "dominantFrameFailure": dominant,
            "dominantFrameCount": dominant_n,
            "worstLineRmsPx": round(float(max(rms_values)), 2) if rms_values else None,
            "medianLineRmsPx": round(float(np.median(rms_values)), 2) if rms_values else None,
            "medianEdgeCropRowFraction": round(float(np.median(crop_rows)), 3) if crop_rows else None,
            "medianEdgeCropColFraction": round(float(np.median(crop_cols)), 3) if crop_cols else None,
        },
        "perFrame": per_frame,
    }

    fails = [f"{e['t']}s: {e.get('status', 'ok')}" for e in per_frame if "corners" not in e]
    if n_ok < math.ceil(MIN_FRAME_COVERAGE * n_frames) or n_ok < 1:
        result["status"] = "uncalibrated"
        result["conditioning"] = {"fieldSpreadM": None}
        result["residual"] = None
        result["reason"] = (
            f"no label-free {MIN_CORRESPONDENCES}-point correspondence set: a full pitch "
            f"quad is recoverable in {n_ok}/{n_frames} sampled frames "
            f"(need {math.ceil(MIN_FRAME_COVERAGE * n_frames)}); dominant failure: "
            f"{dominant} ({dominant_n}/{n_frames} frames); worst boundary-line fit "
            f"{result['measured']['worstLineRmsPx']} px rms; the grass region reaches a frame "
            f"edge on {result['measured']['medianEdgeCropRowFraction']} of rows and "
            f"{result['measured']['medianEdgeCropColFraction']} of columns, so the pitch's own "
            f"corners are outside the 1280x720 frame; frames: "
            + "; ".join(fails[:6]) + (" …" if len(fails) > 6 else ""))
        return result

    img = np.asarray(image_pts, dtype=float)
    fld = np.asarray(field_pts, dtype=float)
    spread = [float(fld[:, 0].max() - fld[:, 0].min()),
              float(fld[:, 1].max() - fld[:, 1].min())]
    result["correspondences"] = {
        "image": [[round(float(u), 3), round(float(v), 3)] for u, v in img],
        "field": [[float(x), float(y)] for x, y in fld],
        "timestamps": [round(float(t), 2) for t in point_ts],
    }
    result["conditioning"] = {"fieldSpreadM": [round(spread[0], 3), round(spread[1], 3)]}
    if len(img) < MIN_CORRESPONDENCES or spread[0] < MIN_FIELD_SPREAD_M or spread[1] < MIN_FIELD_SPREAD_M:
        result["status"] = "uncalibrated"
        result["residual"] = None
        result["reason"] = (
            f"{len(img)} correspondences over {n_ok}/{n_frames} frames: field spread "
            f"{spread[0]:.2f} x {spread[1]:.2f} m is under the {MIN_FIELD_SPREAD_M:.1f} m "
            f"floor on an axis")
        return result

    try:
        H = est.estimate_homography(img, fld)
    except Exception as e:  # noqa: BLE001
        result["status"] = "uncalibrated"
        result["residual"] = None
        result["reason"] = f"served estimator refused the correspondence set: {e}"
        return result

    proj = est.project_points(H, img)
    res_m = np.linalg.norm(proj - fld, axis=1)
    back = est.project_points(np.linalg.inv(H), fld)
    res_px = np.linalg.norm(back - img, axis=1)
    mean_m, max_m = float(res_m.mean()), float(res_m.max())
    result.update({
        "homography": [round(float(v), 10) for v in H.reshape(-1)],
        "goalLine": dict(GOAL_LINE_SPEC),
        "residual": {
            "mean_px": round(float(res_px.mean()), 4),
            "max_px": round(float(res_px.max()), 4),
            "mean_m": round(mean_m, 4),
            "max_m": round(max_m, 4),
        },
    })
    if spread[0] >= MIN_FIELD_SPREAD_M and spread[1] >= MIN_FIELD_SPREAD_M and mean_m <= MAX_MEAN_RESIDUAL_M:
        result["status"] = "calibrated"
    else:
        result["status"] = "uncalibrated"
        result["reason"] = (
            f"mean reprojection residual {mean_m:.2f} m (max {max_m:.2f} m) over {len(img)} "
            f"correspondences at {n_ok} sampled timestamps exceeds the "
            f"{MAX_MEAN_RESIDUAL_M:.1f} m bound: one static image->field map does not hold "
            f"across the clip")
    return result


def build_artifact(manifest: dict, clips_dir: str, k_frames: int, est, est_rel: str,
                   est_sha: str, only: set[str] | None = None) -> dict:
    out = {
        "ticket": "ADAAAA-9564",
        "method": "pitch-boundary corner correspondences; one static fit per clip across "
                  "all sampled timestamps",
        "pitch": {"widthM": PITCH_W_M, "lengthM": PITCH_L_M},
        "grading": {"minFieldSpreadM": MIN_FIELD_SPREAD_M,
                    "maxMeanResidualM": MAX_MEAN_RESIDUAL_M,
                    "minFrameCoverage": MIN_FRAME_COVERAGE,
                    "maxBoundaryLineRmsPx": MAX_LINE_RMS_PX},
        "estimator": {"path": est_rel, "function": "estimate_homography",
                      "sha256_16": est_sha},
        "cost": {"gpuMinutes": 0, "livepeerArms": 0, "jobRows": 0, "deploys": 0,
                 "recreates": 0, "composeOrEnvChanges": 0},
        "clips": {},
    }
    for c in manifest["clips"]:
        if only is not None and c["id"] not in only:
            continue
        name = os.path.basename(c["source"].split(":")[-1])
        clip_path = os.path.join(clips_dir, name)
        if not os.path.exists(clip_path):
            out["clips"][c["id"]] = {"status": "uncalibrated",
                                     "reason": f"stored clip file not found: {name}",
                                     "conditioning": {"fieldSpreadM": None},
                                     "residual": None}
            print(f"{c['id']}: MISSING", flush=True)
            continue
        rec = measure_clip(clip_path, float(c["startS"]), float(c["endS"]), k_frames, est)
        out["clips"][c["id"]] = rec
        m = rec["measured"]
        print(f"{c['id']}: {rec['status']} frames={rec['framesWithPitchQuad']}/{rec['framesSampled']}"
              f" worstRmsPx={m['worstLineRmsPx']} dominant={m['dominantFrameCount']}x"
              f" {m['dominantFrameFailure'][:60]}", flush=True)
    k = sum(1 for v in out["clips"].values() if v["status"] == "calibrated")
    out["summary"] = {
        "calibrated": k,
        "uncalibrated": len(out["clips"]) - k,
        "totalAirings": len(out["clips"]),
    }
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", default="evals/label-manifest.json")
    ap.add_argument("--clips-dir", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--frames-per-clip", type=int, default=10)
    ap.add_argument("--estimator", default=None)
    ap.add_argument("--clips", default=None, help="comma-separated subset of clip ids")
    ap.add_argument("--validate", default=None,
                    help="validate an existing artifact and exit 2 on a contract violation")
    args = ap.parse_args(argv)

    est, est_rel, est_sha = load_estimator(args.estimator)

    if args.validate:
        try:
            doc = json.load(open(args.validate))
            validate_calibrations(doc, est)
        except (ValueError, FileNotFoundError) as e:
            print(f"INVALID {args.validate}: {e}", file=sys.stderr)
            return 2
        k = sum(1 for v in doc["clips"].values() if v["status"] == "calibrated")
        print(f"OK {args.validate}: {len(doc['clips'])} clips, calibrated={k}")
        return 0

    if not args.clips_dir or not args.out:
        print("--clips-dir and --out are required unless --validate is used", file=sys.stderr)
        return 2
    manifest = json.load(open(args.manifest))
    only = set(args.clips.split(",")) if args.clips else None
    out = build_artifact(manifest, args.clips_dir, args.frames_per_clip, est,
                         est_rel, est_sha, only)
    validate_calibrations(out, est)
    with open(args.out, "w") as f:
        json.dump(out, f, indent=2, sort_keys=False)
        f.write("\n")
    print(f"\nCALIBRATED={out['summary']['calibrated']} "
          f"UNCALIBRATED={out['summary']['uncalibrated']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
