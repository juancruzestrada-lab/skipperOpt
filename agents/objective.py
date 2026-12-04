"""
objective.py
Objective agent: turns an image into the scalar F the optimizer minimizes.

No hardware access. Reads the image the acquisition agent reports, computes
the image statistics (as image_analysis.get_obj_value does), and passes the
image itself and the statistics to the evaluator chosen in the config
(objective.evaluator; see agents/evaluators.py):

    "formula" (default)       the original F = |noise_overscan/gain| + penalties
    "claude"                  Claude looks at the image and scores it
    "file.py:function"        your own function of the image

Requests
--------
    evaluate(image_path, iteration) -> {"F": float, "stats": {...}}

stats holds the image statistics and, when the evaluator gives one, its
"note" about the image.
"""

import os

import image_analysis as img

from .base import Agent
from .evaluators import make_evaluator


class ObjectiveAgent(Agent):
    name = "objective"

    def __init__(self, cfg: dict, amplifier: int, output_directory: str,
                 run_name: str = None):
        self.det_cfg          = cfg["detector"]
        self.obj_cfg          = cfg["objective"]
        self.amplifier        = amplifier
        self.output_directory = output_directory
        self.run_name         = run_name
        self.evaluator        = None

    def setup(self):
        log = (os.path.join(self.output_directory,
                            self.run_name + "_claude_evaluations.jsonl")
               if self.run_name else None)
        self.evaluator = make_evaluator(
            self.obj_cfg, self.det_cfg, log_path=log,
            render_dir=os.path.join(self.output_directory, "claude_eval"))

    def on_evaluate(self, image_path: str, iteration: int = None):
        if image_path is None:
            raise RuntimeError(
                f"No .fz image found in {self.output_directory} "
                "— cannot evaluate objective."
            )
        print(f"  Reading: {os.path.basename(image_path)}")
        if self.evaluator is None:
            self.setup()
        data    = img.read_image(image_path, self.amplifier)
        derived = img.compute_derived_stats(data, self.det_cfg)
        stats   = {k: v for k, v in derived.items()
                   if k not in ("active", "overscan")}

        result = self.evaluator(data, stats, iteration=iteration,
                                image_name=os.path.basename(image_path))
        stats.update({k: v for k, v in result.items() if k != "F"})
        return {"F": result["F"], "stats": stats}
