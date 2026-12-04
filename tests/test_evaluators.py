"""
Tests for the image evaluators (agents/evaluators.py, agents/claude_evaluator.py):
the default formula, a user function, and Claude (fake client, no network).

    python3 -m pytest tests -v
"""

import base64
import glob
import json
import os
import sys
from types import SimpleNamespace as NS

import numpy as np
import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [REPO, os.path.join(REPO, "tests", "fake_hw")]

import image_analysis as img                                      # noqa: E402
from agents.evaluators import make_evaluator, describe_evaluator  # noqa: E402
from agents.claude_evaluator import ClaudeEvaluator, SCHEMA       # noqa: E402
from test_claude_optimizer import run_claude_campaign, notebook_entries  # noqa: E402

DET = {"active": {"rows": [2, 30], "cols": [16, 56]},
       "overscan": {"rows": [2, 30], "cols": [89, 98]}}
OBJ = {"max_baseline": 1000, "penalties": [
    {"type": "negative_gain", "coefficient": 0.5, "power": 0.333, "params": {}}]}


def image(signal, seed=0):
    rng = np.random.default_rng(seed)
    data = 5000 + rng.normal(0, 600, (75, 100))
    data[:, :85] += signal
    return data


def stats_of(data):
    d = img.compute_derived_stats(data, DET)
    return {k: v for k, v in d.items() if k not in ("active", "overscan")}


def test_formula_is_the_default_and_unchanged():
    ev = make_evaluator(OBJ, DET)
    for signal in (1500, -1500):
        data = image(signal)
        derived = img.compute_derived_stats(data, DET)
        assert ev(data, stats_of(data))["F"] == img.compute_objective(derived, OBJ)
    assert describe_evaluator(OBJ).startswith("formula")


def test_user_function_from_file(tmp_path):
    f = tmp_path / "my_eval.py"
    f.write_text("import numpy as np\n"
                 "def score(image, stats, cfg):\n"
                 "    return 1000.0 / max(stats['gain'], 1.0)\n"
                 "def with_note(image, stats, cfg):\n"
                 "    return {'F': float(np.std(image)), 'note': cfg['tag']}\n"
                 "def broken(image, stats, cfg):\n"
                 "    return float('nan')\n")
    data = image(2000)
    ev = make_evaluator({"evaluator": f"{f}:score"}, DET)
    assert ev(data, stats_of(data))["F"] == pytest.approx(1000 / stats_of(data)["gain"])
    ev = make_evaluator({"evaluator": f"{f}:with_note", "tag": "hi"}, DET)
    assert ev(data, stats_of(data))["note"] == "hi"
    with pytest.raises(ValueError, match="finite"):
        make_evaluator({"evaluator": f"{f}:broken"}, DET)(data, stats_of(data))
    with pytest.raises(ValueError, match="Unknown objective evaluator"):
        make_evaluator({"evaluator": "nonsense"}, DET)


class FakeClient:
    def __init__(self, scores):
        self.scores, self.requests = list(scores), []
        self.beta = self
        self.messages = self

    def create(self, **params):
        self.requests.append(params)
        reply = {"score": self.scores.pop(0), "observation": "uniform signal | ok"}
        usage = NS(input_tokens=1500, output_tokens=200,
                   cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return NS(stop_reason="end_turn", stop_details=None, model=params["model"],
                  usage=usage, content=[NS(type="thinking", thinking="looked"),
                                        NS(type="text", text=json.dumps(reply))])


def test_claude_evaluator_requests_and_log(tmp_path):
    cfg = {"evaluator": "claude", "claude": {"criterion": "Bright, uniform flat field."}}
    client = FakeClient([4.0, 2.5, 12.0])
    log = tmp_path / "run_claude_evaluations.jsonl"
    ev = ClaudeEvaluator(cfg, DET, log_path=str(log),
                         render_dir=str(tmp_path / "claude_eval"), client=client)
    results = [ev(image(s, seed=i), stats_of(image(s, seed=i)), iteration=i + 1,
                  image_name=f"optimize_{i}.fz") for i, s in enumerate((800, 1600, 1700))]

    assert [r["F"] for r in results] == [4.0, 2.5, 10.0]       # clipped to 0-10
    assert results[0]["note"] == "uniform signal | ok"

    first, second, third = client.requests
    system = first["system"][0]["text"]
    assert "Bright, uniform flat field." in system
    assert "rows 2-29, columns 16-55" in system
    assert first["output_config"]["format"]["schema"] == SCHEMA
    assert first["fallbacks"] == "default"
    png = base64.b64decode(first["messages"][0]["content"][0]["source"]["data"])
    assert png.startswith(b"\x89PNG")
    text = first["messages"][0]["content"][1]["text"]
    assert "first image of the campaign" in text and "Reference" not in text
    # From the 2nd image on: the best so far as reference, and the history.
    text = third["messages"][0]["content"][1]["text"]
    assert "Reference (right panel): optimize_1.fz, scored 2.50" in text
    assert "1 | optimize_0.fz | 4.00 |" in text and "2 | optimize_1.fz | 2.50 |" in text

    lines = [json.loads(l) for l in log.read_text().splitlines()]
    assert [l["F"] for l in lines] == [4.0, 2.5, 10.0]
    assert lines[1]["reference"] == "optimize_0.fz"
    assert lines[0]["cost_usd"] == pytest.approx((1500 * 4 + 200 * 20) / 1e6)
    assert sorted(os.listdir(tmp_path / "claude_eval")) == [
        "optimize_0.png", "optimize_1.png", "optimize_2.png"]


def test_claude_evaluator_needs_a_criterion():
    with pytest.raises(ValueError, match="criterion"):
        ClaudeEvaluator({"evaluator": "claude", "claude": {}}, DET, client=FakeClient([]))


def test_gp_run_scored_by_claude_end_to_end(tmp_path):
    proc = run_claude_campaign(
        tmp_path, 5, optimizer={"type": "gp", "n_initial_points": 4},
        objective={"evaluator": "claude",
                   "claude": {"criterion": "Most signal for the noise."}})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count("Claude evaluator: score") == 5
    (out,) = glob.glob(str(tmp_path / "images" / "skipper" / "ai" / "*"))
    (log,) = glob.glob(os.path.join(out, "*_claude_evaluations.jsonl"))
    assert len(open(log).readlines()) == 5
    assert len(glob.glob(os.path.join(out, "claude_eval", "*.png"))) == 5
    (header, body), = notebook_entries(tmp_path)
    assert 'objective: Claude image evaluator, 0 (best) to 10, criterion: ' \
           '"Most signal for the noise."' in body


def test_claude_optimizer_sees_evaluator_notes(tmp_path):
    proc = run_claude_campaign(
        tmp_path, 6, objective={"evaluator": "claude",
                                "claude": {"criterion": "Most signal for the noise."}})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count("Claude proposes:") == 2
    (out,) = glob.glob(str(tmp_path / "images" / "skipper" / "ai" / "*"))
    msgs = [json.loads(l) for l in open(glob.glob(os.path.join(out, "*_messages.jsonl"))[0])]
    notes = [m["payload"]["stats"]["note"] for m in msgs
             if m.get("sender") == "objective" and "stats" in m.get("payload", {})]
    assert len(notes) == 6 and notes[0].startswith("signal ")
