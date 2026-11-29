"""INC-10 / ADAAAA-9545: the three-class eval contract + per-class metric.

Pins the GOAL / NEAR_MISS / non-event taxonomy on `evals/label-manifest.json`
and the per-class accounting in `evals/metrics_runner.py`:

- AC1: every clip carries an explicit `class`, and `groundTruth.isHighlight`
  still reproduces the legacy INC-9 number (60.0% precision).
- AC3: on the committed INC-9 trace the per-class report is the literal oracle
  GOAL precision 4/10 = 40.0%, GOAL recall live 2/2 + VOD 2/2, NEAR_MISS recall
  0/4, near_miss->GOAL confusion 4, non-event clip FP 2/4 = 50.0%.
- AC4: the slice replay (four near_miss clips decided NEAR_MISS) is the literal
  arithmetic 4/6 = 66.7% GOAL precision, NEAR_MISS recall 4/4, non-event FP
  unchanged at 2/4.

Pure stdlib, no ffmpeg/GPU: the whole ticket is local accounting over a
committed trace. Runs as `python3 evals/tests/test_metrics_runner_per_class.py`
or under pytest.
"""
import copy
import json
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_EVALS = os.path.dirname(_HERE)
sys.path.insert(0, _EVALS)
import metrics_runner  # noqa: E402

_MANIFEST = os.path.join(_EVALS, "label-manifest.json")
_TRACE = os.path.join(_EVALS, "inc9-trace-frames.json")
_RUNNER = os.path.join(_EVALS, "metrics_runner.py")

_NEAR_MISS_CLIPS = {"soc-near-01", "soc-near-02", "soc-off-01", "soc-off-02"}


def _load():
    manifest = json.load(open(_MANIFEST))
    trace = json.load(open(_TRACE))
    clips, accept, sport = metrics_runner.load_manifest(_MANIFEST)
    return manifest, trace, clips, accept, sport


def _score(events, clips, accept):
    return metrics_runner.compute(clips, events, {"totalCandidates": 49,
                                                  "rejected": 18}, {},
                                  accept, per_class=True)[0]


# ----------------------------------------------------------- AC1: contract ---
def test_every_clip_carries_one_of_the_three_classes():
    manifest, _, _, _, _ = _load()
    clips = manifest["clips"]
    assert len(clips) == 12
    got = {c["id"]: c.get("class") for c in clips}
    assert all(v in ("goal", "near_miss", "non_event") for v in got.values()), got

    # The mapping is the ruling's: goal / near_goal+off_target / the rest.
    expected = {
        "soc-goal-01": "goal", "soc-goal-02": "goal",
        "soc-goal-03": "goal", "soc-goal-04": "goal",
        "soc-near-01": "near_miss", "soc-near-02": "near_miss",
        "soc-off-01": "near_miss", "soc-off-02": "near_miss",
        "soc-warm-01": "non_event", "soc-warm-02": "non_event",
        "soc-lull-01": "non_event", "soc-replay-01": "non_event",
    }
    assert got == expected
    counts = {cls: sum(1 for v in got.values() if v == cls)
              for cls in ("goal", "near_miss", "non_event")}
    assert counts == {"goal": 4, "near_miss": 4, "non_event": 4}
    # phase -> class never contradicts the explicit field
    for c in clips:
        assert metrics_runner.CLASS_BY_PHASE[c["phase"]] == c["class"]


def test_ground_truth_isHighlight_is_untouched_by_the_contract():
    manifest, _, _, _, _ = _load()
    for c in manifest["clips"]:
        assert isinstance(c["groundTruth"]["isHighlight"], bool)
        assert c["groundTruth"]["eventType"] in ("GOAL", None)
        # legacy 2-class oracle: goal + near_goal are highlights, rest are not
        assert c["groundTruth"]["isHighlight"] == (c["phase"] in ("goal", "near_goal"))


# ------------------------------------------------- AC3: baseline + legacy ---
def test_legacy_precision_still_reproduces_the_inc9_number():
    _, trace, clips, accept, _ = _load()
    m, _ = metrics_runner.compute(clips, trace["events"], trace["stageA"],
                                  trace["tracking"], accept)
    assert m["precision"] == 0.6                      # 6 TP / (6 TP + 4 FP)
    assert m["recallHits"] == 6 and m["positivesN"] == 6
    assert m["goalFpUnits"] == 4 and m["negativesN"] == 6
    assert m["recallLive"] == 1.0 and m["recallVod"] == 1.0
    # The legacy dict is unchanged when per_class is not requested.
    assert "perClass" not in m


def test_baseline_per_class_oracle_literals():
    _, trace, clips, accept, _ = _load()
    pc = _score(trace["events"], clips, accept)["perClass"]

    g, nm, ne = pc["goal"], pc["nearMiss"], pc["nonEvent"]
    assert pc["clipsN"] == 12 and pc["unclassifiedN"] == 0
    assert (g["n"], nm["n"], ne["n"]) == (4, 4, 4)

    assert g["precision"] == {"hits": 4, "n": 10, "pct": 40.0}
    assert g["recallLive"] == {"hits": 2, "n": 2, "pct": 100.0}
    assert g["recallVod"] == {"hits": 2, "n": 2, "pct": 100.0}
    assert g["recall"] == {"hits": 4, "n": 4, "pct": 100.0}

    assert nm["recall"] == {"hits": 0, "n": 4, "pct": 0.0}
    assert nm["toGoalConfusion"] == {
        "count": 4, "n": 4, "pct": 100.0,
        "clipIds": ["soc-near-01", "soc-near-02", "soc-off-01", "soc-off-02"],
    }

    # soc-warm-01/02 decided GOAL; the lull and replay windows stayed empty.
    assert ne["falsePositiveClips"] == {
        "count": 2, "n": 4, "pct": 50.0,
        "clipIds": ["soc-warm-01", "soc-warm-02"],
    }
    decided = {ev["clipId"] for ev in trace["events"]
               if ev.get("type") == "decision"
               and ev.get("decision", {}).get("isHighlight")}
    assert "soc-lull-01" not in decided and "soc-replay-01" not in decided


# ------------------------------------------------- AC4: slice replay oracle ---
def _slice_replay(trace):
    """Flip every decision on the four near_miss clips to a NEAR_MISS verdict."""
    t = copy.deepcopy(trace)
    flipped = 0
    for ev in t["events"]:
        if ev.get("type") != "decision" or ev.get("clipId") not in _NEAR_MISS_CLIPS:
            continue
        ev["decision"] = dict(ev["decision"], eventType="NEAR_MISS",
                              nearMiss=True, isHighlight=False)
        flipped += 1
    return t, flipped


def test_slice_replay_oracle_literals():
    _, trace, clips, accept, _ = _load()
    replay, flipped = _slice_replay(trace)
    assert flipped == 14   # every decision on the four near_miss clips
    # (near-01 4, near-02 2, off-01 5, off-02 3)
    pc = _score(replay["events"], clips, accept)["perClass"]

    g, nm, ne = pc["goal"], pc["nearMiss"], pc["nonEvent"]
    assert g["precision"] == {"hits": 4, "n": 6, "pct": 66.7}   # 4/6 = 66.7
    assert g["recallLive"] == {"hits": 2, "n": 2, "pct": 100.0}
    assert g["recallVod"] == {"hits": 2, "n": 2, "pct": 100.0}
    assert nm["recall"] == {"hits": 4, "n": 4, "pct": 100.0}
    assert nm["toGoalConfusion"]["count"] == 0
    # The class signal alone does not touch the non-event false positives.
    assert ne["falsePositiveClips"] == {
        "count": 2, "n": 4, "pct": 50.0,
        "clipIds": ["soc-warm-01", "soc-warm-02"],
    }
    # The legacy 2-class lens cannot see the class signal: on the same correct
    # NEAR_MISS verdicts it silently re-reads near_goal as a negative, so its
    # precision moves 60.0% -> 66.7% and recall drops to 4/6 while the per-class
    # report shows NEAR_MISS recalled 4/4. That shape difference is the gap this
    # ticket closes (and why the class signal alone caps at 66.7%).
    legacy, _ = metrics_runner.compute(clips, replay["events"], replay["stageA"],
                                       replay["tracking"], accept)
    assert legacy["precision"] == 4 / 6
    assert legacy["precision"] != 0.6
    assert legacy["recallHits"] == 4 and legacy["positivesN"] == 6


# -------------------------------------------------- AC2: CLI + degradation ---
def test_cli_per_class_flag_prints_counts_and_percentages():
    out = subprocess.run(
        [sys.executable, _RUNNER, _MANIFEST, _TRACE, "--per-class"],
        cwd=os.path.dirname(_EVALS), capture_output=True, text=True,
    ).stdout
    assert "per-class report (INC-10 three-class taxonomy)" in out
    assert "GOAL       precision" in out and "4/10 = 40.0%" in out
    assert "GOAL       recall live" in out and "2/2 = 100.0%" in out
    assert "NEAR_MISS  recall" in out and "0/4 = 0.0%" in out
    assert "4/4 = 100.0%  ids=soc-near-01,soc-near-02,soc-off-01,soc-off-02" in out
    assert "2/4 = 50.0%  ids=soc-warm-01,soc-warm-02" in out


def test_cli_without_per_class_flag_prints_no_per_class_table():
    out = subprocess.run(
        [sys.executable, _RUNNER, _MANIFEST, _TRACE],
        cwd=os.path.dirname(_EVALS), capture_output=True, text=True,
    ).stdout
    assert "per-class" not in out
    assert "got=0.600 bar=0.700" in out   # legacy precision row, unchanged


def test_unclassified_manifest_degrades_to_incomplete_not_a_crash(tmp_path):
    # A windows-shaped manifest carries no class/phase: per-class must say so.
    manifest = tmp_path / "windows.json"
    manifest.write_text(json.dumps({"sport": "soccer", "windows": [
        {"id": "w1", "t_start": 0, "t_end": 10, "ground_truth": "goal"},
    ]}))
    clips, accept, _ = metrics_runner.load_manifest(str(manifest))
    m, _ = metrics_runner.compute(clips, [], {}, {}, accept, per_class=True)
    assert m["perClass"]["unclassifiedN"] == 1
    assert m["perClass"]["goal"]["precision"]["pct"] is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            if "tmp_path" in fn.__code__.co_varnames[:fn.__code__.co_argcount]:
                import tempfile
                with tempfile.TemporaryDirectory() as d:
                    from pathlib import Path
                    fn(Path(d))
            else:
                fn()
            print(f"PASS {name}")
    print("all per-class contract tests passed")
