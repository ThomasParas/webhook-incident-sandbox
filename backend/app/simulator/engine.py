"""Entry point of the simulator: (fault, seed, noise) in, a fully determined run out."""

import random
from datetime import UTC, datetime, timedelta

from app.domain import FaultType, NoiseLevel
from app.simulator.builder import Sim, SimulatedRun, finish
from app.simulator.catalog import SCENARIOS

EPOCH = datetime(2026, 10, 1, tzinfo=UTC)


def generate(fault: FaultType, seed: int, noise: NoiseLevel) -> SimulatedRun:
    """Signal and noise use separate random streams, so changing the noise level never changes the
    incident itself, only the request numbering around it."""
    scenario = SCENARIOS[fault]
    signal = random.Random(f"{fault}|{seed}|signal")
    hour, minute = scenario.starts_at or (signal.randint(8, 18), signal.randint(0, 59))
    started_at = EPOCH + timedelta(days=signal.randint(0, 27), hours=hour, minutes=minute)
    sim = Sim(started_at, signal)
    draft = scenario.inject(sim)
    return finish(sim, draft, fault, seed, noise, random.Random(f"{fault}|{seed}|{noise}|noise"))
