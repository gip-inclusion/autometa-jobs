from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.auth import require_api_key
from orchestrator.db import get_session
from orchestrator.dispatch import _dispatch_one
from orchestrator.models import TERMINAL_STATUSES, Pipeline, Run, RunEvent, RunStatus
from orchestrator.schemas import PipelineCreate, PipelineRead, PipelineUpdate, RunRead, RunTrigger

router = APIRouter(prefix="/pipelines", tags=["pipelines"], dependencies=[Depends(require_api_key)])


@router.post("", response_model=PipelineRead, status_code=201)
async def create_pipeline(body: PipelineCreate, session: AsyncSession = Depends(get_session)) -> Pipeline:
    pipeline = Pipeline(name=body.name, system_prompt=body.system_prompt, config=body.config)
    session.add(pipeline)
    await session.commit()
    await session.refresh(pipeline)
    return pipeline


@router.get("", response_model=list[PipelineRead])
async def list_pipelines(session: AsyncSession = Depends(get_session)) -> list[Pipeline]:
    rows = await session.execute(select(Pipeline).order_by(Pipeline.created_at.desc()))
    return list(rows.scalars())


@router.get("/{pipeline_id}", response_model=PipelineRead)
async def get_pipeline(pipeline_id: UUID, session: AsyncSession = Depends(get_session)) -> Pipeline:
    pipeline = await session.get(Pipeline, pipeline_id)
    if pipeline is None:
        raise HTTPException(404, "pipeline not found")
    return pipeline


@router.patch("/{pipeline_id}", response_model=PipelineRead)
async def update_pipeline(
    pipeline_id: UUID, body: PipelineUpdate, session: AsyncSession = Depends(get_session)
) -> Pipeline:
    pipeline = await session.get(Pipeline, pipeline_id)
    if pipeline is None:
        raise HTTPException(404, "pipeline not found")
    if body.name is not None:
        pipeline.name = body.name
    if body.system_prompt is not None:
        pipeline.system_prompt = body.system_prompt
    if body.config is not None:
        pipeline.config = body.config
    await session.commit()
    await session.refresh(pipeline)
    return pipeline


@router.delete("/{pipeline_id}", response_model=PipelineRead)
async def delete_pipeline(pipeline_id: UUID, session: AsyncSession = Depends(get_session)) -> PipelineRead:
    """Delete a pipeline with its runs and their events; refused while a run is not terminal."""
    # Locks, held until commit: the pipeline row keeps new runs out (see trigger_run),
    # the run rows keep late worker callbacks out (see _authed_run).
    pipeline = await session.get(Pipeline, pipeline_id, with_for_update=True)
    if pipeline is None:
        raise HTTPException(404, "pipeline not found")
    statuses = await session.scalars(
        select(Run.status).where(Run.pipeline_id == pipeline_id).order_by(Run.id).with_for_update()
    )
    if any(status not in TERMINAL_STATUSES for status in statuses):
        raise HTTPException(409, "pipeline has a run in progress")
    deleted = PipelineRead.model_validate(pipeline)
    runs = select(Run.id).where(Run.pipeline_id == pipeline_id)
    await session.execute(delete(RunEvent).where(RunEvent.run_id.in_(runs)))
    await session.execute(delete(Run).where(Run.pipeline_id == pipeline_id))
    await session.delete(pipeline)
    await session.commit()
    return deleted


@router.post("/{pipeline_id}/runs", response_model=RunRead, status_code=201)
async def trigger_run(pipeline_id: UUID, body: RunTrigger, session: AsyncSession = Depends(get_session)) -> Run:
    # FOR KEY SHARE, the lock the INSERT takes anyway: wait for a concurrent DELETE, then 404 rather than a broken FK.
    pipeline = await session.get(Pipeline, pipeline_id, with_for_update={"read": True, "key_share": True})
    if pipeline is None:
        raise HTTPException(404, "pipeline not found")

    if body.idempotency_key:
        existing = await session.execute(
            select(Run).where(Run.pipeline_id == pipeline_id, Run.idempotency_key == body.idempotency_key)
        )
        prior = existing.scalar_one_or_none()
        if prior is not None:
            return prior

    run = Run(
        pipeline_id=pipeline_id,
        status=RunStatus.queued,
        input_uri=body.input_uri,
        idempotency_key=body.idempotency_key,
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)

    # Inline best-effort dispatch — gives us low-latency starts even if cron
    # is the steady-state driver.
    try:
        await _dispatch_one()
    except Exception:
        pass

    await session.refresh(run)
    return run
