"""Shared route dependencies."""

from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ScenarioRun

Session = Annotated[AsyncSession, Depends(get_session)]


async def load_run(run_id: str, session: Session) -> ScenarioRun:
    run = await session.get(ScenarioRun, run_id)
    if run is None:
        raise HTTPException(404, f"No run {run_id}")
    return run


Run = Annotated[ScenarioRun, Depends(load_run)]
