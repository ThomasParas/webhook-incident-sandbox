"""The eval datasets. Each tier is graded in the same way but is a dataset of its own.

- standard: two traffic seeds per fault type, at varying noise levels (24 cases).
- hard: indirect evidence, decoy symptoms and causes outside the list. See `simulator/hard.py`.
"""

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from itertools import cycle
from typing import Literal, get_args

from app.domain import FaultType, NoiseLevel
from app.llm.triager import build_context, facts_from_sim
from app.simulator.builder import SimulatedRun
from app.simulator.engine import generate
from app.simulator.hard import HARD_SCENARIOS, generate_hard

Tier = Literal["standard", "hard"]
TIERS: tuple[Tier, ...] = get_args(Tier)

SEEDS = (101, 202)
_NOISE = [NoiseLevel.LOW, NoiseLevel.MEDIUM, NoiseLevel.HIGH]


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    run: SimulatedRun


@lru_cache
def build_dataset(tier: Tier = "standard") -> tuple[EvalCase, ...]:
    """Each fault is seen at two different noise levels, and every level is used about equally often."""
    if tier == "hard":
        return tuple(
            EvalCase(f"hard-{s.key}-{noise}", generate_hard(s, noise))
            for s, noise in zip(HARD_SCENARIOS, cycle(_NOISE), strict=False)
        )
    cases = []
    for i, fault in enumerate(FaultType):
        for j, seed in enumerate(SEEDS):
            noise = _NOISE[(i + j) % len(_NOISE)]
            cases.append(EvalCase(f"{fault}-{seed}-{noise}", generate(fault, seed, noise)))
    return tuple(cases)


@lru_cache
def dataset_hash(tier: Tier = "standard") -> str:
    """Changes whenever the evidence or labels change, so runs on different data are not compared
    as if they were alike."""
    digest = hashlib.sha256()
    for case in build_dataset(tier):
        digest.update(build_context(case.run.events, facts_from_sim(case.run)).encode())
        digest.update(case.run.ground_truth.model_dump_json().encode())
    return digest.hexdigest()[:12]


def tier_of(stored_hash: str) -> Tier | None:
    """The tier a stored run used, or None if that dataset has changed since."""
    return next((t for t in TIERS if dataset_hash(t) == stored_hash), None)
