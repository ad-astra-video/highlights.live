"""Falsifier tests for the INC-10 per-clip goal-line calibration surface of
evals/drive_inc8.py (ADAAAA-9556).

The alpha2 measurement pass needs the drive to ship a REAL frame->field
homography + goal-line plane, otherwise perceive's goal-line classifier grades
IMAGE PIXELS as METRES and fabricates a `ballOutcome`. Perceive degrades a bad
calibration *silently* (it keeps the prior session calibration and only logs a
warning), so on the box a malformed file would surface as an all-absent
`ballOutcome` column in the trace -- indistinguishable from "no goal was
scored". These tests pin the loud refusal that closes that hole, and prove the
calibration payload reaches BOTH the perceive `/analyze` body and the decide
`/highlight` body.

No network, no box, no GPU, no ffmpeg: the HTTP layer is faked with a local
ThreadingHTTPServer that records every request body it is handed, and
`extract_frames` / `crowd_energy_from_audio` are stubbed.
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import drive_inc8 as drive  # noqa: E402

DRIVE = os.path.join(os.path.dirname(__file__), "..", "drive_inc8.py")

H9 = [0.01, 0.0, -0.3, 0.0, 0.02, -0.4, 0.0, 0.0, 1.0]
GOAL_LINE = {"axis": "y", "position": 0.0, "mouthMin": 30.34, "mouthMax": 37.66}


# --------------------------------------------------------------- fake serve ---
class _Handler(BaseHTTPRequestHandler):
    """Records every body. Adopts a calibration exactly like the deployed
    perceive: a body carrying `homography`/`goalLine` makes the session emit
    field-space velocity + the goal attestation; an uncalibrated body stays in
    image space (`homography: false`) and emits no goal fields.
    """

    protocol_version = "HTTP/1.1"
    calls = {"analyze": [], "highlight": []}
    # When False the fake ignores the calibration and reports image space, i.e.
    # the silent-non-adoption case the harness must shout about.
    adopt = True

    def log_message(self, *a):  # silence
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        calibrated = (
            type(self).adopt
            and isinstance(body.get("homography"), list)
            and isinstance(body.get("goalLine"), dict)
        )
        ts = float(body.get("timestamp") or 0.0)
        if self.path.endswith("/analyze"):
            type(self).calls["analyze"].append(body)
            evidence = {
                "ballVelocity": {
                    "speedMps": 12.5,
                    "posXm": 33.9, "posYm": 0.4,
                    "homography": bool(calibrated),
                },
            }
            if calibrated:
                evidence.update({"goalCrossed": True, "ballOutcome": "goal"})
            payload = {
                "candidate": {
                    "eventType": "GOAL",
                    "timestamp": ts,
                    "ballVelocity": evidence["ballVelocity"],
                },
                "observation": {
                    "type": "observation",
                    "seq": body.get("seq"),
                    "timestamp": ts,
                    "tracks": [],
                    "objects": [],
                    "evidence": evidence,
                    **(evidence if calibrated else {}),
                },
            }
        else:  # /highlight
            type(self).calls["highlight"].append(body)
            ev = body.get("evidence") or {}
            attested = ev.get("goalCrossed") is True or ev.get("ballOutcome") == "goal"
            payload = {
                "isHighlight": bool(attested),
                "eventType": body.get("eventType"),
                "score": 90.0 if attested else 15.0,
                "reason": "attested" if attested else "no attestation",
            }
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def fake_servers():
    _Handler.calls = {"analyze": [], "highlight": []}
    _Handler.adopt = True
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_port}", _Handler.calls
    srv.shutdown()


# ------------------------------------------------------------------ helpers ---
@pytest.fixture()
def clip_and_manifest(tmp_path, monkeypatch):
    """One existing (empty) clip + a two-frame window, frames stubbed out."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "clips": [{"id": "c1", "mode": "live", "source": str(clip),
                   "startS": 0.0, "endS": 2.0}],
    }))
    # drive_inc8's extract_frames yields (index, timestamp, b64) tuples.
    monkeypatch.setattr(
        drive, "extract_frames",
        lambda p, fps, s, e, td, *a, **k: [(0, 0.5, "ZmFrZTA="), (1, 1.5, "ZmFrZTE=")],
    )
    monkeypatch.setattr(drive, "crowd_energy_from_audio", lambda *a, **k: (0.0, ""))
    return manifest, tmp_path


def _run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["drive_inc8.py", *argv])
    return drive.main()


def _homography_file(tmp_path, doc, name="cal.json"):
    p = tmp_path / name
    p.write_text(json.dumps(doc))
    return str(p)


def _base_args(manifest, tmp_path, url, *extra):
    return ["--manifest", str(manifest), "--perceive", url, "--decide", url,
            "--out", str(tmp_path / "trace.json"), *extra]


# ------------------------------------------------------------------- AC1 ------
def test_parser_defaults_are_none_and_help_lists_both_flags():
    """AC1: both flags exist and default to None (an uncalibrated run is legal)."""
    parser = drive.build_parser()
    ns = parser.parse_args([])
    assert ns.homography is None
    assert ns.goal_line is None
    # The pre-change defaults must be untouched by the new surface.
    assert ns.fps == 1.0 and ns.game_hint == "soccer" and ns.decide_frames == 3
    assert ns.dry_run is False

    helptext = subprocess.run([sys.executable, DRIVE, "--help"],
                              capture_output=True, text=True)
    assert helptext.returncode == 0, helptext.stderr
    assert "--homography" in helptext.stdout
    assert "--goal-line" in helptext.stdout


def test_no_calibration_run_is_byte_identical_to_the_old_wire(
        clip_and_manifest, fake_servers, monkeypatch):
    """AC1: passing neither flag must reproduce baeffed8's request bodies exactly."""
    manifest, tmp_path = clip_and_manifest
    url, calls = fake_servers
    assert _run(monkeypatch, *_base_args(manifest, tmp_path, url)) == 0

    assert calls["analyze"] and calls["highlight"]
    for body in calls["analyze"]:
        assert set(body) == {"seq", "timestamp", "image", "gameHint", "preferLabels"}
    for body in calls["highlight"]:
        assert "calibration" not in body
        assert "goalCrossed" not in body["evidence"]
        assert "ballOutcome" not in body["evidence"]
    trace = json.loads((tmp_path / "trace.json").read_text())
    assert "calibration" not in trace


def test_no_calibration_dry_run_still_parses_and_exits_zero(
        clip_and_manifest, monkeypatch, capsys):
    """AC1: the existing dry-run path is unchanged by the new flags."""
    manifest, tmp_path = clip_and_manifest
    rc = _run(monkeypatch, "--manifest", str(manifest), "--perceive", "http://127.0.0.1:1",
              "--decide", "http://127.0.0.1:1", "--dry-run",
              "--out", str(tmp_path / "trace.json"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry: 2 frames" in out
    # No calibration banner and no extra stdout lines: an uncalibrated dry run
    # prints exactly what baeffed8 printed.
    assert not any(line.startswith("calibration:") for line in out.splitlines())


# ------------------------------------------------------------------- AC2 ------
def test_goal_line_without_homography_refuses_loudly(
        clip_and_manifest, fake_servers, monkeypatch, capsys):
    """AC2: a goal line with no calibration must never run (pixels-as-metres)."""
    manifest, tmp_path = clip_and_manifest
    url, calls = fake_servers
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url,
                                       "--goal-line", json.dumps(GOAL_LINE)))
    err = capsys.readouterr().err
    assert rc != 0, "a goal line without --homography must exit non-zero"
    assert "--homography" in err, err
    assert "REFUSING" in err
    # It must refuse BEFORE touching the pipeline (no fabricated trace either).
    assert calls["analyze"] == [] and calls["highlight"] == []
    assert not (tmp_path / "trace.json").exists()


# ------------------------------------------------------------------- AC3 ------
def test_missing_homography_file_names_the_path_and_the_fault(
        clip_and_manifest, fake_servers, monkeypatch, capsys):
    manifest, tmp_path = clip_and_manifest
    url, calls = fake_servers
    missing = str(tmp_path / "nope.json")
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url, "--homography", missing))
    err = capsys.readouterr().err
    assert rc != 0
    assert missing in err
    assert "cannot read" in err
    assert calls["analyze"] == [] and calls["highlight"] == []


def test_malformed_calibration_json_names_the_parse_error(
        clip_and_manifest, fake_servers, monkeypatch, capsys):
    manifest, tmp_path = clip_and_manifest
    url, _ = fake_servers
    bad = tmp_path / "bad.json"
    bad.write_text("{not json at all")
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url, "--homography", str(bad)))
    err = capsys.readouterr().err
    assert rc != 0
    assert str(bad) in err
    assert "not valid JSON" in err


def test_wrong_shaped_homography_names_the_path_and_the_shape(
        clip_and_manifest, fake_servers, monkeypatch, capsys):
    manifest, tmp_path = clip_and_manifest
    url, _ = fake_servers
    path = _homography_file(tmp_path, [1.0, 0.0, -0.3, 0.0, 0.02, -0.4])
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url, "--homography", path))
    err = capsys.readouterr().err
    assert rc != 0
    assert path in err
    assert "9 numbers" in err


def test_singular_homography_is_refused(clip_and_manifest, fake_servers, monkeypatch, capsys):
    """A singular H maps every image point onto one line: metres become noise."""
    manifest, tmp_path = clip_and_manifest
    url, _ = fake_servers
    path = _homography_file(tmp_path, [1, 2, 3, 2, 4, 6, 0, 0, 1])
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url, "--homography", path))
    err = capsys.readouterr().err
    assert rc != 0
    assert path in err and "singular" in err


def test_malformed_goal_line_spec_is_refused(clip_and_manifest, fake_servers,
                                             monkeypatch, capsys):
    """Perceive silently DROPS a spec with a bad axis; the harness must not."""
    manifest, tmp_path = clip_and_manifest
    url, _ = fake_servers
    path = _homography_file(tmp_path, H9)
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url,
                                       "--homography", path,
                                       "--goal-line", '{"axis": "z", "position": 0.0}'))
    err = capsys.readouterr().err
    assert rc != 0
    assert "--goal-line" in err and "axis" in err


# ------------------------------------------------------------------- AC4 ------
def test_calibration_reaches_both_perceive_and_decide(
        clip_and_manifest, fake_servers, monkeypatch):
    """AC4: the calibration lands on every /analyze and every /highlight body."""
    manifest, tmp_path = clip_and_manifest
    url, calls = fake_servers
    path = _homography_file(tmp_path, H9)
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url,
                                       "--homography", path,
                                       "--goal-line", json.dumps(GOAL_LINE)))
    assert rc == 0

    assert len(calls["analyze"]) == 2
    for body in calls["analyze"]:
        # exactly the deployed GoalLineCalibration keys, nothing invented
        assert body["homography"] == H9
        assert body["goalLine"] == GOAL_LINE

    assert len(calls["highlight"]) == 2
    for body in calls["highlight"]:
        # provenance carriage: which calibration graded this call's geometry
        assert body["calibration"]["homography"] == H9
        assert body["calibration"]["goalLine"] == GOAL_LINE
        # consumed carriage: the fields decide's Evidence model actually gates on
        assert body["evidence"]["goalCrossed"] is True
        assert body["evidence"]["ballOutcome"] == "goal"

    trace = json.loads((tmp_path / "trace.json").read_text())
    assert trace["calibration"]["homography"] == H9
    assert trace["calibration"]["goalLine"] == GOAL_LINE


def test_nested_matrix_and_file_carried_goal_line_are_accepted(
        clip_and_manifest, fake_servers, monkeypatch):
    """One artifact per camera: the file may carry the 3x3 and the goal line."""
    manifest, tmp_path = clip_and_manifest
    url, calls = fake_servers
    path = _homography_file(tmp_path, {
        "homography": [[0.01, 0.0, -0.3], [0.0, 0.02, -0.4], [0.0, 0.0, 1.0]],
        "goalLine": GOAL_LINE,
    })
    assert _run(monkeypatch, *_base_args(manifest, tmp_path, url,
                                         "--homography", path)) == 0
    for body in calls["analyze"]:
        assert body["homography"] == H9          # flattened row-major, same order
        assert body["goalLine"] == GOAL_LINE


def test_conflicting_goal_line_sources_are_refused(clip_and_manifest, fake_servers,
                                                   monkeypatch, capsys):
    manifest, tmp_path = clip_and_manifest
    url, _ = fake_servers
    path = _homography_file(tmp_path, {"homography": H9, "goalLine": GOAL_LINE})
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url, "--homography", path,
                                       "--goal-line", json.dumps(GOAL_LINE)))
    err = capsys.readouterr().err
    assert rc != 0
    assert "goalLine" in err and "ambiguous" in err


# ------------------------------------------------- unadopted calibration ------
def test_perceive_reporting_image_space_is_loud(
        clip_and_manifest, fake_servers, monkeypatch, capsys):
    """A calibration the served perceive did not adopt must not be silent.

    Perceive keeps the prior session calibration on a bad value; the run then
    grades nothing and the trace reads as "no goals". Shout once on stderr.
    """
    manifest, tmp_path = clip_and_manifest
    url, _ = fake_servers
    _Handler.adopt = False
    path = _homography_file(tmp_path, H9)
    rc = _run(monkeypatch, *_base_args(manifest, tmp_path, url, "--homography", path,
                                       "--goal-line", json.dumps(GOAL_LINE)))
    err = capsys.readouterr().err
    assert rc == 0
    assert err.count("homography=false") == 1, err
    assert "--homography was sent" in err
