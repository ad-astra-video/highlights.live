"""INC-10 / ADAAAA-9544: the two defects that kept ``ballOutcome`` from ever
becoming a production gate.

AC1 — pixel-as-metre classification. ``GoalLineDetector.update()`` grades field
metres; a ``BallVelocity`` with ``homography: false`` is image space (pixels).
The pipeline must not feed it to the detector, and must emit no
``goalCrossed``/``ballOutcome`` fields (absent, never fabricated).

AC2 — 28 m default mouth. ``GoalLineSpec`` must default to a real 7.32 m goal
centred on the cross axis, so a wide delivery 12 m from centre is not a goal.

``$0`` build increment: pure Python geometry, no GPU, no deploy, no leg.
"""
from typing import cast

import numpy as np
import pytest

import app as app_mod
from app import process_frame
from app.goal_plane import GoalLineDetector, GoalLineSignal, GoalLineSpec
from app.pitch_homography import homography_from_pitch_rect, project_points

DT = 1.0 / 60.0
# The real laws-of-the-game goal mouth width. Asserted as a literal so this
# falsifier runs on the base tree too (where the constant does not exist).
REAL_GOAL_MOUTH_M = 7.32

# Synthetic broadcast camera on NORMALIZED image coords, field 68x105 m --
# the same convention test_ball_signal.py / test_pitch_homography.py use.
NORM_IMAGE_CORNERS = [(0.06, 0.94), (0.94, 0.94), (0.30, 0.10), (0.70, 0.10)]
FIELD_CORNERS = [(0.0, 0.0), (68.0, 0.0), (0.0, 105.0), (68.0, 105.0)]
H = homography_from_pitch_rect(NORM_IMAGE_CORNERS, FIELD_CORNERS)
H_FI = np.linalg.inv(H)  # field -> image (normalized)


class _SpyDetector:
    """Records exactly what the goal-line detector is fed."""

    def __init__(self, signal=None):
        self.calls = []
        self.signal = signal

    def update(self, pos, speed, ts):
        self.calls.append((pos, speed, ts))
        # Mimic GoalLineDetector: a gap frame never produces a signal.
        return self.signal if pos is not None else None


class _FakeDetector:
    """One canned Florence frame of objects per ``detect()`` call."""

    def __init__(self, objects_per_frame):
        self._frames = list(objects_per_frame)
        self._i = 0

    def detect(self, rgb, vocabulary=None):
        if self._i < len(self._frames):
            out = self._frames[self._i]
            self._i += 1
            return out
        return []


def _ball_frame(cx, cy, half=0.006):
    return [{"label": "soccer ball", "confidence": 0.9,
             "bbox": [cx - half, cy - half, cx + half, cy + half]}]


def _feed(det, positions, speeds, start_ts=0.0):
    out = None
    for k, (pos, speed) in enumerate(zip(positions, speeds)):
        out = det.update(pos, speed, ts=start_ts + k * DT)
    return out


# ---------------------------------------------------------------- AC1 guard
def test_goal_signal_requires_field_space_velocity(monkeypatch):
    """homography:false -> the detector is fed a gap and no goal fields are
    emitted; homography:true -> the field position is fed and fields are
    emitted. Both directions run through ``process_frame``, so this is the
    real pipeline wiring, not a helper in isolation."""
    from app.session import SessionState
    from app.tracker import IoUTracker

    monkeypatch.delenv("PERCEIVE_PITCH_HOMOGRAPHY", raising=False)
    monkeypatch.delenv("PERCEIVE_GOAL_LINE", raising=False)

    # -- direction 1: image space must not be graded as metres --------------
    state = SessionState(session_id="s-9544-uncalibrated")
    state.tracker = IoUTracker()
    state.goal_line_spec = GoalLineSpec()  # defaults; detector would be built
    spy = _SpyDetector(signal=GoalLineSignal(True, "goal"))
    state.goal_line_detector = spy
    state.homography = None

    frames = []
    cx, cy = 0.30, 0.80
    for _k in range(10):
        frames.append(_ball_frame(cx, cy))
        cx += 0.02
        cy -= 0.02
    monkeypatch.setattr(app_mod, "get_detector", lambda lora_ref=None: _FakeDetector(frames))

    saw_image_velocity = False
    for k in range(10):
        obs, _cand = process_frame(state, seq=k, timestamp=k * DT, image_b64="")
        ev = obs.get("evidence") or {}
        if ev.get("ballVelocity"):
            saw_image_velocity = True
            assert ev["ballVelocity"]["homography"] is False
        assert "goalCrossed" not in ev, ev
        assert "ballOutcome" not in ev, ev
    assert saw_image_velocity, "expected an image-space ballVelocity in evidence"
    assert spy.calls, "the detector should still be told each frame is a gap"
    assert all(pos is None for pos, _s, _t in spy.calls), spy.calls

    # -- direction 2: a homography velocity IS field space ------------------
    state = SessionState(session_id="s-9544-calibrated")
    state.tracker = IoUTracker()
    state.homography = H
    # Goal on the right end-line at X=11, mouth spanning Y in [15, 25].
    state.goal_line_spec = GoalLineSpec(axis="x", position=11.0,
                                        mouth_min=15.0, mouth_max=25.0)
    spy = _SpyDetector(signal=GoalLineSignal(True, "goal"))
    state.goal_line_detector = spy

    frames = []
    ball_field = np.array([10.9, 20.0])
    for _k in range(10):
        img = project_points(H_FI, [(float(ball_field[0]), float(ball_field[1]))])[0]
        frames.append(_ball_frame(float(img[0]), float(img[1])))
        ball_field = ball_field + np.array([12.0, 0.0]) * DT
    monkeypatch.setattr(app_mod, "get_detector", lambda lora_ref=None: _FakeDetector(frames))

    saw_goal_fields = False
    for k in range(10):
        obs, _cand = process_frame(state, seq=k, timestamp=k * DT, image_b64="")
        ev = obs.get("evidence") or {}
        if "ballOutcome" in ev:
            saw_goal_fields = True
            assert ev["goalCrossed"] is True
            assert ev["ballOutcome"] == "goal"
            break
    assert saw_goal_fields, "a field-space velocity must emit goalCrossed/ballOutcome"
    fed_positions = [pos for pos, _s, _t in spy.calls if pos is not None]
    assert fed_positions, "the detector must be fed field-metre positions"

    # Synthetic velocity dicts, both directions, at the guard boundary itself.
    guard = getattr(app_mod, "_goal_line_ball_pos", None)
    assert guard is not None, "the field-space guard helper must exist"
    assert guard({"posXm": 340.0, "posYm": 0.55, "speedMps": 900.0,
                  "homography": False}) is None
    assert guard({"posXm": 34.0, "posYm": -1.0}) is None  # absent flag fails closed
    assert guard({"posXm": 34.0, "posYm": -1.0, "homography": True}) == (34.0, -1.0)


# ----------------------------------------------------------- AC2 mouth width
def test_default_mouth_is_real_7_32m_goal():
    """The default spec describes a real 7.32 m goal centred on the cross axis:
    a crossing 3 m from centre is a goal; 12 m from centre is not."""
    spec = GoalLineSpec()
    mouth_min, mouth_max = cast(float, spec.mouth_min), cast(float, spec.mouth_max)
    assert mouth_max - mouth_min == pytest.approx(REAL_GOAL_MOUTH_M)
    centre = (mouth_min + mouth_max) / 2.0
    assert centre == pytest.approx(34.0)  # 68 m cross axis, corner origin

    # 3 m from centre -> inside the mouth -> goal.
    det = GoalLineDetector(spec)
    sig = _feed(det, [(centre + 3.0, 8.0), (centre + 3.0, 4.0),
                      (centre + 3.0, 1.0), (centre + 3.0, -1.0)],
                [12.0, 13.0, 13.0, 12.0])
    assert sig is not None
    assert sig.goalCrossed is True
    assert sig.ballOutcome == "goal"

    # 12 m from centre -> outside the mouth -> the non-goal outcome the spec
    # already defines (a shot that crossed wide at pace is off_target).
    det = GoalLineDetector(spec)
    sig = _feed(det, [(centre + 12.0, 8.0), (centre + 12.0, 4.0),
                      (centre + 12.0, 1.0), (centre + 12.0, -1.0)],
                [12.0, 11.0, 12.0, 11.0])
    assert sig is not None
    assert sig.ballOutcome != "goal"
    assert sig.ballOutcome == "off_target"

    # from_dict without explicit bounds gets the same real mouth, never 20..48.
    parsed = GoalLineSpec.from_dict({})
    assert parsed is not None
    p_min, p_max = cast(float, parsed.mouth_min), cast(float, parsed.mouth_max)
    assert p_max - p_min == pytest.approx(REAL_GOAL_MOUTH_M)
    assert p_min != 20.0 and p_max != 48.0

    # An explicit calibration mouth is still used verbatim.
    explicit = GoalLineSpec(axis="x", position=68.0, mouth_min=40.0, mouth_max=65.0)
    assert (explicit.mouth_min, explicit.mouth_max) == (40.0, 65.0)
    # An axis="x" default is centred on the 105 m length axis.
    default_x = GoalLineSpec(axis="x")
    dx_min, dx_max = cast(float, default_x.mouth_min), cast(float, default_x.mouth_max)
    assert (dx_min + dx_max) / 2.0 == pytest.approx(52.5)
    assert dx_max - dx_min == pytest.approx(REAL_GOAL_MOUTH_M)
