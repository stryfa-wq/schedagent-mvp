"""Solver weights and runtime configuration.

Weights live in ``config.json`` at the project root (or the path given by
``APS_CONFIG``).  Nothing in the solver hard-codes an objective weight.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"


class Weights(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Priority 1 is the most important.  Keys are strings because JSON object
    # keys are strings; the helper below accepts an int priority.
    tardiness_weight_by_priority: dict[str, int] = Field(
        default_factory=lambda: {"1": 100, "2": 50, "3": 10, "4": 5, "5": 1}
    )
    changeover_minute_weight: int = 1
    changeover_event_weight: int = 0
    max_time_in_seconds: float = 10.0
    num_search_workers: int = 1
    random_seed: int = 0

    def tardiness_weight(self, priority: int) -> int:
        return int(self.tardiness_weight_by_priority.get(str(priority), 0))


def load_weights(path: str | os.PathLike[str] | None = None) -> Weights:
    """Load weights from an explicit path, ``APS_CONFIG``, or the repo root."""
    candidate = Path(path) if path is not None else None
    if candidate is None:
        env_path = os.environ.get("APS_CONFIG")
        if env_path:
            candidate = Path(env_path)
        elif DEFAULT_CONFIG_PATH.exists():
            candidate = DEFAULT_CONFIG_PATH
    if candidate is None:
        return Weights()
    with candidate.open("r", encoding="utf-8") as handle:
        return Weights.model_validate(json.load(handle))
