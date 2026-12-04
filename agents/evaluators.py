"""
evaluators.py
Image evaluators: how the objective agent turns an image into the F that the
optimizer minimizes.

Chosen with config["objective"]["evaluator"]:

    "formula" (default)
        F = min(|noise_overscan / gain|, max_baseline) + penalties, exactly
        as image_analysis.compute_objective. Nothing changes for configs that
        do not set "evaluator".

    "claude"
        Claude looks at each image and scores it against the criterion you
        write in config["objective"]["claude"]["criterion"]. See
        agents/claude_evaluator.py.

    "my_eval.py:score" or "some_module:score"
        Your own Python function, from a file (path relative to where you run
        optimize_agents.py) or from an importable module. It is called as
            score(image, stats, cfg)
        image: 2D numpy array of the amplifier's HDU (raw ADU)
        stats: the image statistics below
        cfg:   config["objective"], for any settings your function needs
        and returns F (a number, lower is better) or a dict with "F" and,
        optionally, "note" (text kept with the measurement).

Every evaluator is called as evaluate(image, stats, iteration, image_name)
and returns a dict with "F" and optionally "note". The image statistics
(gain, noise_overscan, noise_active, charge_overscan, charge_active) are
computed for every image whatever the evaluator, so the progress files, the
logbook and the Claude optimizer keep seeing them.
"""

import importlib
import importlib.util
import math
import os

import image_analysis as img


def make_evaluator(obj_cfg: dict, det_cfg: dict, log_path: str = None,
                   render_dir: str = None):
    """The evaluator selected by obj_cfg["evaluator"] (default "formula")."""
    kind = obj_cfg.get("evaluator", "formula")
    if kind == "formula":
        return FormulaEvaluator(obj_cfg)
    if kind == "claude":
        from .claude_evaluator import ClaudeEvaluator
        return ClaudeEvaluator(obj_cfg, det_cfg, log_path=log_path,
                               render_dir=render_dir)
    if ":" in kind:
        return FunctionEvaluator(kind, obj_cfg)
    raise ValueError(
        f"Unknown objective evaluator '{kind}'. Use \"formula\", \"claude\", "
        "or \"file.py:function\" / \"module:function\" for your own function.")


def describe_evaluator(obj_cfg: dict) -> str:
    """One line for logs and the lab notebook."""
    kind = obj_cfg.get("evaluator", "formula")
    if kind == "formula":
        return "formula (|noise_overscan/gain| + penalties)"
    if kind == "claude":
        criterion = obj_cfg.get("claude", {}).get("criterion", "").strip()
        short = criterion if len(criterion) <= 120 else criterion[:117] + "..."
        return f'Claude image evaluator, 0 (best) to 10, criterion: "{short}"'
    return f"custom function {kind}"


def checked(result, source: str) -> dict:
    """Normalize an evaluator's result to {"F": float, ...} and check it."""
    if not isinstance(result, dict):
        result = {"F": result}
    if "F" not in result:
        raise ValueError(f"{source} returned a dict without 'F': {result}")
    F = float(result["F"])
    if not math.isfinite(F):
        raise ValueError(f"{source} returned F = {F}; it must be a finite number.")
    return {**result, "F": F}


class FormulaEvaluator:
    def __init__(self, obj_cfg: dict):
        self.obj_cfg = obj_cfg

    def __call__(self, image, stats, iteration=None, image_name=None):
        return {"F": img.compute_objective(stats, self.obj_cfg)}


class FunctionEvaluator:
    def __init__(self, spec: str, obj_cfg: dict):
        target, _, name = spec.rpartition(":")
        if target.endswith(".py"):
            path = os.path.abspath(target)
            if not os.path.exists(path):
                raise FileNotFoundError(f"Evaluator file not found: {path}")
            mod_spec = importlib.util.spec_from_file_location(
                os.path.splitext(os.path.basename(path))[0], path)
            module = importlib.util.module_from_spec(mod_spec)
            mod_spec.loader.exec_module(module)
        else:
            module = importlib.import_module(target)
        self.fn = getattr(module, name)
        self.spec, self.obj_cfg = spec, obj_cfg

    def __call__(self, image, stats, iteration=None, image_name=None):
        return checked(self.fn(image, dict(stats), self.obj_cfg), self.spec)
