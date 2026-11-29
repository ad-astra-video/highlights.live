"""ADAAAA-9564: the per-clip calibration artifact contract.

Pins `evals/adaaa_9564/calibrations.json` and the validator in
`evals/adaaa_9564/calibrate_clips.py`:

- AC1: the artifact covers exactly the 12 clip ids in
  `evals/label-manifest.json`, and every record is either a calibrated record
  (9-number row-major homography + >= 4 correspondences + residuals +
  conditioning) or an `uncalibrated` record with a non-empty measured reason.
  No record is half-shaped and no clip is silently defaulted.
- AC2 falsifiers: a 3-correspondence record and an 8-number homography are
  REFUSED (raise / exit 2), never defaulted. The served estimator itself
  refuses a 3-point set.
- AC3: the calibrated/uncalibrated count is a first-class number in the
  artifact (`summary`) and matches a recount of the records.

Pure stdlib + numpy against committed files: no ffmpeg, no box, no GPU.
Runs under pytest or directly (`python3 evals/tests/test_calibrations_9564.py`).
"""
import copy
import json
import os
import subprocess
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_EVALS = os.path.dirname(_HERE)
_ROOT = os.path.dirname(_EVALS)
sys.path.insert(0, _EVALS)

import importlib.util  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "calibrate_clips_9564", os.path.join(_EVALS, "adaaa_9564", "calibrate_clips.py"))
cal = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = cal
_SPEC.loader.exec_module(cal)  # type: ignore[union-attr]

_MANIFEST = os.path.join(_EVALS, "label-manifest.json")
_ARTIFACT = os.path.join(_EVALS, "adaaa_9564", "calibrations.json")
_TOOL = os.path.join(_EVALS, "adaaa_9564", "calibrate_clips.py")

_H9 = [0.0113, 0.0002, -0.42, 0.0001, 0.019, -0.31, 1e-6, 2e-6, 1.0]
_GOAL_LINE = {"axis": "y", "position": 0.0, "mouthMin": 30.34, "mouthMax": 37.66}


def _doc():
    return json.load(open(_ARTIFACT))


def _manifest_ids():
    return [c["id"] for c in json.load(open(_MANIFEST))["clips"]]


def _calibrated_record():
    """A well-formed calibrated record built from the served estimator."""
    est, _, _ = cal.load_estimator()
    img = [[100.0, 150.0], [420.0, 150.0], [430.0, 300.0], [90.0, 300.0],
           [260.0, 225.0], [255.0, 120.0]]
    fld = [[0.0, 0.0], [68.0, 0.0], [68.0, 105.0], [0.0, 105.0],
           [34.0, 52.5], [34.0, 4.0]]
    H = est.estimate_homography(img, fld)
    proj = est.project_points(H, img)
    err = ((proj - fld) ** 2).sum(axis=1) ** 0.5
    back = est.project_points(H, img)
    px = ((back - img) ** 2).sum(axis=1) ** 0.5
    return {
        "status": "calibrated",
        "homography": [float(v) for v in H.reshape(-1)],
        "goalLine": dict(_GOAL_LINE),
        "correspondences": {"image": img, "field": fld},
        "residual": {"mean_px": round(float(px.mean()), 4), "max_px": round(float(px.max()), 4),
                     "mean_m": round(float(err.mean()), 4), "max_m": round(float(err.max()), 4)},
        "conditioning": {"fieldSpreadM": [68.0, 105.0]},
    }


# ------------------------------------------------------------------ AC1 ------
def test_artifact_covers_every_manifest_clip_id():
    doc = _doc()
    assert sorted(doc["clips"]) == sorted(_manifest_ids())
    assert len(doc["clips"]) == 12
    assert {c["id"] for c in json.load(open(_MANIFEST))["clips"]} == set(doc["clips"])


def test_artifact_validates_and_every_record_is_a_full_record():
    doc = _doc()
    cal.validate_calibrations(doc)          # raises on any half-shaped record
    for clip_id, rec in doc["clips"].items():
        assert rec["status"] in ("calibrated", "uncalibrated"), clip_id
        if rec["status"] == "uncalibrated":
            assert isinstance(rec.get("reason"), str) and rec["reason"].strip(), clip_id
            # no silent default: an uncalibrated clip carries no homography
            assert "homography" not in rec and "goalLine" not in rec, clip_id
            assert rec.get("residual") is None or rec["residual"].get("mean_m") is None
            # the reason is machine-checkable: the measured blocker is present
            assert rec["framesSampled"] == 10
            assert rec["framesWithPitchQuad"] == 0
            assert rec["measured"]["worstLineRmsPx"] is not None
        else:
            assert len(rec["homography"]) == 9
            assert len(rec["correspondences"]["image"]) >= 4
            assert len(rec["correspondences"]["image"]) == len(rec["correspondences"]["field"])


def test_every_emitted_homography_is_nine_numbers_row_major_and_accepted():
    est, _, _ = cal.load_estimator()
    doc = _doc()
    calibrated = [cid for cid, r in doc["clips"].items() if r["status"] == "calibrated"]
    # k may be 0 on this clip set; the shape rule is then pinned on a built record
    records = [doc["clips"][cid] for cid in calibrated] or [_calibrated_record()]
    for rec in records:
        assert len(rec["homography"]) == 9
        assert all(isinstance(v, (int, float)) for v in rec["homography"])
        mat = est.project_points(__import__("numpy").asarray(rec["homography"], float).reshape(3, 3),
                                 rec["correspondences"]["image"])
        assert mat.shape == (len(rec["correspondences"]["image"]), 2)


# ------------------------------------------------------------------ AC3 ------
def test_count_is_a_first_class_number_and_matches_the_records():
    doc = _doc()
    s = doc["summary"]
    recount = sum(1 for r in doc["clips"].values() if r["status"] == "calibrated")
    assert s["calibrated"] == recount
    assert s["uncalibrated"] == len(doc["clips"]) - recount
    assert s["calibrated"] + s["uncalibrated"] == 12 == s["totalAirings"]
    # per-clip numbers are emitted, not prose (nulls are explicit, never absent)
    for rec in doc["clips"].values():
        assert "conditioning" in rec and "fieldSpreadM" in rec["conditioning"]
        assert "residual" in rec


# ----------------------------------------------------- AC2 falsifiers -------
def test_three_correspondences_are_refused_not_defaulted():
    est, _, _ = cal.load_estimator()
    doc = {"clips": {"soc-goal-01": _calibrated_record()}}
    doc["clips"]["soc-goal-01"]["correspondences"] = {
        "image": [[100.0, 150.0], [420.0, 150.0], [430.0, 300.0]],
        "field": [[0.0, 0.0], [68.0, 0.0], [68.0, 105.0]],
    }
    with pytest.raises(ValueError, match=">= 4 correspondences"):
        cal.validate_calibrations(doc, est)
    # and the served estimator refuses it directly
    with pytest.raises(ValueError, match="need >= 4"):
        est.estimate_homography([[0, 0], [1, 0], [1, 1]], [[0, 0], [1, 0], [1, 1]])


def test_eight_number_homography_is_refused(tmp_path):
    doc = {"clips": {"soc-goal-01": _calibrated_record()}}
    doc["clips"]["soc-goal-01"]["homography"] = _H9[:8]
    with pytest.raises(ValueError, match="exactly 9 numbers"):
        cal.validate_calibrations(doc)
    path = tmp_path / "bad-h.json"
    path.write_text(json.dumps(doc))
    r = subprocess.run([sys.executable, _TOOL, "--validate", str(path)],
                       capture_output=True, text=True)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert "exactly 9 numbers" in r.stderr


def test_three_correspondence_artifact_exits_2(tmp_path):
    doc = {"clips": {"soc-goal-01": _calibrated_record()}}
    doc["clips"]["soc-goal-01"]["correspondences"] = {
        "image": [[100.0, 150.0], [420.0, 150.0], [430.0, 300.0]],
        "field": [[0.0, 0.0], [68.0, 0.0], [68.0, 105.0]],
    }
    path = tmp_path / "three.json"
    path.write_text(json.dumps(doc))
    r = subprocess.run([sys.executable, _TOOL, "--validate", str(path)],
                       capture_output=True, text=True)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert ">= 4 correspondences" in r.stderr


def test_uncalibrated_record_without_a_reason_is_refused():
    doc = {"clips": {"soc-goal-01": {"status": "uncalibrated", "reason": "   "}}}
    with pytest.raises(ValueError, match="measured reason"):
        cal.validate_calibrations(doc)


def test_half_calibrated_record_is_refused():
    rec = _calibrated_record()
    rec["status"] = "uncalibrated"
    rec["reason"] = "looks uncalibrated"
    with pytest.raises(ValueError, match="must not carry homography"):
        cal.validate_calibrations({"clips": {"soc-goal-01": rec}})


def test_residual_that_does_not_match_its_correspondences_is_refused():
    bad = copy.deepcopy(_calibrated_record())
    bad["residual"]["mean_m"] = bad["residual"]["mean_m"] + 1.0
    with pytest.raises(ValueError, match="does not match the correspondence set"):
        cal.validate_calibrations({"clips": {"soc-goal-01": bad}})
