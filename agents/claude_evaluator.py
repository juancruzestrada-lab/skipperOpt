"""
claude_evaluator.py
Claude as the image evaluator: it looks at each image and scores it against
a criterion the operator writes in the config. Select it with:

    "objective": {
        "evaluator": "claude",
        "claude": {
            "criterion": "Your definition of a good image, in plain words.",
            "model": "claude-opus-5-5",
            "effort": "high",
            "reference": true
        },
        ... (formula settings, ignored by this evaluator)
    }

F is Claude's score from 0 (meets the criterion as well as any image could)
to 10 (useless for it); the optimizer, GP or Claude, minimizes it as before.

What Claude receives for each image
-----------------------------------
- A picture of the amplifier's image (overscan level subtracted, grey scale)
  with the active and overscan regions marked, and the column profile.
- With "reference": true (default), the best-scored image so far, drawn on
  the same display scale, so scores stay consistent through the campaign.
- The image statistics (gain, noise, ...) and the scores and observations
  given to the earlier images of the campaign.

Each evaluation (score, observation, a summary of Claude's thinking, tokens
and a cost estimate) is appended to <run>_claude_evaluations.jsonl next to
the progress CSV, and the picture Claude saw is saved in claude_eval/ in the
same directory.

Scores of earlier images are kept in memory only: a resumed run starts the
evaluator's history afresh.

Needs `python3 -m pip install anthropic` and an API key in ANTHROPIC_API_KEY
(or an `ant auth login` profile).
"""

import base64
import io
import json
import os
from datetime import datetime

import numpy as np

from .claude_optimizer import (DEFAULT_MODEL, _create_with_retry, _fmt_cost,
                               _usage_of, estimate_cost)

DEFAULT_EFFORT = "high"
MAX_SCORE = 10.0

SYSTEM_PROMPT = """\
You evaluate images from a Skipper-CCD read out by an LTA controller, during \
a closed-loop tuning campaign: an optimizer sets the operating voltages and \
clock levels, exposes the CCD to an LED for a fixed time, reads out an \
image, and asks you to score it. The optimizer tries to minimize your score, \
so the score is what decides which settings win.

Score each image against the operator's criterion below, from 0 to 10:
0 = meets the criterion as well as any image could; 10 = useless for it \
(for example no usable signal, an inverted or broken readout). Use the \
scale consistently through the whole campaign: an image that is clearly \
better than another must get a lower score, and images that look equally \
good must get the same score. Do not let differences you cannot see in the \
picture or in the statistics move the score.

Operator's criterion:
{criterion}

What you receive for each image:
- A picture of one amplifier's image, {shape}, with the overscan level \
subtracted (ADU, grey scale, brighter = more charge). The solid box is the \
active region (rows {active_rows}, columns {active_cols}) and the dashed box \
the overscan (rows {os_rows}, columns {os_cols}). Below it, the column \
profile: the median over the active-region rows, for every column.
- When available, the best-scored image so far, as a reference, drawn on \
the same display scale in the same picture.
- Image statistics in ADU: gain = median(active) - median(overscan), the \
LED signal; noise_overscan = std of the overscan (read noise proxy); \
noise_active = std of the active region; charge_overscan and charge_active \
= the medians.
- The scores and observations you gave to earlier images of this campaign.

Reply with the score and a short observation (one or two sentences) of \
what you see in the image: signal level and uniformity, and any defects \
such as trails, smearing, bad columns, saturation, an inverted signal or \
an unusual overscan."""

SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "number"},
        "observation": {"type": "string"},
    },
    "required": ["score", "observation"],
    "additionalProperties": False,
}

STAT_KEYS = ("gain", "noise_overscan", "noise_active",
             "charge_overscan", "charge_active")


def _regions(det_cfg):
    a, o = det_cfg["active"], det_cfg["overscan"]
    return (tuple(a["rows"]), tuple(a["cols"])), (tuple(o["rows"]), tuple(o["cols"]))


def render(panels, det_cfg) -> bytes:
    """
    PNG of one or more images on a common display scale, with the regions
    marked and their column profiles. panels: list of (title, 2D array).
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    (ar, ac), (orr, oc) = _regions(det_cfg)
    shown = []
    for title, data in panels:
        data = np.asarray(data, dtype=float)
        os_region = data[orr[0]:orr[1], oc[0]:oc[1]]
        shown.append((title, data - np.median(os_region), float(np.std(os_region))))
    noise = max(s for _, _, s in shown) or 1.0
    vmin = -3 * noise
    vmax = max(max(np.percentile(d, 99.5) for _, d, _ in shown), 3 * noise)

    n = len(shown)
    fig, axes = plt.subplots(2, n, figsize=(4.6 * n, 5.6), squeeze=False,
                             gridspec_kw={"height_ratios": [1.6, 1]})
    for k, (title, d, _) in enumerate(shown):
        ax = axes[0, k]
        im = ax.imshow(d, cmap="gray", vmin=vmin, vmax=vmax, origin="lower",
                       interpolation="nearest", aspect="auto")
        for (r, c), ls in (((ar, ac), "-"), ((orr, oc), "--")):
            ax.add_patch(Rectangle((c[0] - 0.5, r[0] - 0.5), c[1] - c[0],
                                   r[1] - r[0], fill=False, edgecolor="#f2c14e",
                                   linewidth=1.2, linestyle=ls))
        ax.set_title(title, fontsize=10)
        ax.set_xlabel("column")
        ax.set_ylabel("row")
        fig.colorbar(im, ax=ax, label="ADU above overscan")
        axp = axes[1, k]
        axp.plot(np.median(d[ar[0]:ar[1]], axis=0), color="#2a78d6", linewidth=1.2)
        axp.axhline(0, color="#6b6b6b", linewidth=0.8)
        axp.axvspan(ac[0] - 0.5, ac[1] - 0.5, color="#f1f1ef", zorder=0)
        axp.axvspan(oc[0] - 0.5, oc[1] - 0.5, color="#f1f1ef", zorder=0)
        axp.set_ylim(vmin, vmax)
        axp.set_xlim(-0.5, d.shape[1] - 0.5)
        axp.set_xlabel("column")
        axp.set_ylabel("median of active rows (ADU)")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100)
    plt.close(fig)
    return buf.getvalue()


def _fmt_stats(stats: dict) -> str:
    return ", ".join(f"{k} {stats[k]:.4g}" for k in STAT_KEYS if k in stats)


class ClaudeEvaluator:
    def __init__(self, obj_cfg: dict, det_cfg: dict, log_path: str = None,
                 render_dir: str = None, client=None):
        cfg = obj_cfg.get("claude", {})
        self.criterion = str(cfg.get("criterion", "")).strip()
        if not self.criterion:
            raise ValueError(
                'objective.evaluator is "claude" but objective.claude.criterion '
                "is empty: write what a good image is, in plain words.")
        self.model      = cfg.get("model", DEFAULT_MODEL)
        self.effort     = cfg.get("effort", DEFAULT_EFFORT)
        self.max_tokens = int(cfg.get("max_tokens", 16000))
        self.reference  = bool(cfg.get("reference", True))
        self.det_cfg    = det_cfg
        self.log_path   = log_path
        self.render_dir = render_dir
        (ar, ac), (orr, oc) = _regions(det_cfg)
        self._regions_text = dict(active_rows=f"{ar[0]}-{ar[1] - 1}",
                                  active_cols=f"{ac[0]}-{ac[1] - 1}",
                                  os_rows=f"{orr[0]}-{orr[1] - 1}",
                                  os_cols=f"{oc[0]}-{oc[1] - 1}")
        self.history    = []      # earlier evaluations of this campaign
        self.best       = None    # (F, name, image, stats) of the best so far
        self.total_cost = 0.0
        if client is None:
            import anthropic
            client = anthropic.Anthropic()
        self.client = client

    def _system(self, shape) -> str:
        return SYSTEM_PROMPT.format(criterion=self.criterion,
                                    shape=f"{shape[0]} rows x {shape[1]} columns",
                                    **self._regions_text)

    def _history_text(self) -> str:
        if not self.history:
            return "This is the first image of the campaign."
        rows = ["Earlier images (# | image | score | statistics | observation):"]
        rows += [f"{h['n']} | {h['image']} | {h['F']:.2f} | {_fmt_stats(h['stats'])} | "
                 f"{h['observation']}" for h in self.history]
        return "\n".join(rows)

    def __call__(self, image, stats, iteration=None, image_name=None):
        name = image_name or f"image {len(self.history) + 1}"
        panels = [(f"to score: {name}", image)]
        ref = self.best if self.reference else None
        if ref is not None:
            panels.append((f"reference: {ref[1]} (score {ref[0]:.2f})", ref[2]))
        png = render(panels, self.det_cfg)
        if self.render_dir:
            os.makedirs(self.render_dir, exist_ok=True)
            with open(os.path.join(self.render_dir,
                                   os.path.splitext(name)[0] + ".png"), "wb") as f:
                f.write(png)

        text = [f"Image to score: {name}. Statistics: {_fmt_stats(stats)}."]
        if ref is not None:
            text.append(f"Reference (right panel): {ref[1]}, scored {ref[0]:.2f}. "
                        f"Statistics: {_fmt_stats(ref[3])}.")
        text.append(self._history_text())
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": base64.standard_b64encode(png).decode()}},
            {"type": "text", "text": "\n\n".join(text)},
        ]

        response = _create_with_retry(
            self.client,
            model=self.model,
            max_tokens=self.max_tokens,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=[{"type": "text", "text": self._system(np.shape(image)),
                     "cache_control": {"type": "ephemeral"}}],
            thinking={"type": "adaptive", "display": "summarized"},
            output_config={"effort": self.effort,
                           "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": content}],
        )
        if response.stop_reason == "refusal":
            raise RuntimeError(f"Claude declined to score {name}: {response.stop_details}")
        if response.stop_reason == "max_tokens":
            raise RuntimeError("Claude's reply was cut off; raise "
                               "objective.claude.max_tokens.")
        reply = json.loads([b.text for b in response.content if b.type == "text"][-1])
        F = float(np.clip(float(reply["score"]), 0.0, MAX_SCORE))
        observation = str(reply["observation"]).strip()
        thinking = "\n".join(b.thinking for b in response.content
                             if b.type == "thinking" and getattr(b, "thinking", ""))
        served_by = getattr(response, "model", None)
        served_by = served_by if isinstance(served_by, str) else self.model
        usage = _usage_of(response)
        cost = estimate_cost(served_by, usage)
        self.total_cost = (None if cost is None or self.total_cost is None
                           else self.total_cost + cost)

        stats_only = {k: stats[k] for k in STAT_KEYS if k in stats}
        self.history.append({"n": len(self.history) + 1, "image": name, "F": F,
                             "stats": stats_only, "observation": observation})
        if self.best is None or F < self.best[0]:
            self.best = (F, name, np.array(image), stats_only)

        print(f"  Claude evaluator: score {F:.2f} for {name}: {observation}")
        print(f"  Evaluator tokens: {usage['input_tokens']} in, "
              f"{usage['output_tokens']} out, {_fmt_cost(cost)}; "
              f"campaign so far {_fmt_cost(self.total_cost)}")
        if self.log_path:
            with open(self.log_path, "a") as f:
                f.write(json.dumps({
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "iteration": iteration, "image": name, "F": F,
                    "observation": observation, "reference": ref[1] if ref else None,
                    "stats": stats_only, "thinking_summary": thinking,
                    "served_by": served_by, "usage": usage, "cost_usd": cost,
                }) + "\n")
        return {"F": F, "note": observation, "evaluator_cost_usd": cost}
