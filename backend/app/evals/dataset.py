"""The eval dataset: two traffic seeds per fault type, at varying noise levels (24 cases)."""

import hashlib
from dataclasses import dataclass
from functools import lru_cache

from app.domain import FaultType, NoiseLevel
from app.llm.triager import build_context, facts_from_sim
from app.simulator.builder import SimulatedRun
from app.simulator.engine import generate

SEEDS = (101, 202)
_NOISE = [NoiseLevel.LOW, NoiseLevel.MEDIUM, NoiseLevel.HIGH]


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    run: SimulatedRun


@lru_cache
def build_dataset() -> tuple[EvalCase, ...]:
    """Each fault is seen at two different noise levels, and every level is used equally often."""
    cases = []
    for i, fault in enumerate(FaultType):
        for j, seed in enumerate(SEEDS):
            noise = _NOISE[(i + j) % len(_NOISE)]
            cases.append(EvalCase(f"{fault}-{seed}-{noise}", generate(fault, seed, noise)))
    return tuple(cases)


@lru_cache
def dataset_hash() -> str:
    """Changes whenever the evidence or labels change, so runs on different data are not compared
    as if they were alike."""
    digest = hashlib.sha256()
    for case in build_dataset():
        digest.update(build_context(case.run.events, facts_from_sim(case.run)).encode())
        digest.update(case.run.ground_truth.model_dump_json().encode())
    return digest.hexdigest()[:12]
