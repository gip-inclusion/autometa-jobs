"""DELETE /pipelines/{id} against concurrent requests, on a real Postgres (row locks cannot be mocked).

Skipped unless PIPOMETA_TEST_DATABASE_URL is set (postgresql+asyncpg://...). Each test works in its own
throwaway schema.

Each race is made deterministic by holding the first request just before its COMMIT until the second one
is seen waiting on a lock.
"""

import asyncio
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from fastapi import HTTPException
from orchestrator.models import Base, Pipeline, Run, RunEvent, RunStatus
from orchestrator.routes import pipelines, runs
from orchestrator.schemas import EventIn, RunTrigger
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

URL = os.environ.get("PIPOMETA_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="PIPOMETA_TEST_DATABASE_URL not set")


@asynccontextmanager
async def _database():
    schema = f"test_{uuid4().hex}"
    settings = {"search_path": schema, "application_name": schema}
    engine = create_async_engine(URL, poolclass=NullPool, connect_args={"server_settings": settings})
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


async def _seed(sessions, status=None):
    """One pipeline, plus one run with one event when `status` is given."""
    async with sessions() as session:
        pipeline = Pipeline(name="agent-veille", system_prompt="p", config={})
        session.add(pipeline)
        await session.flush()
        if status is None:
            await session.commit()
            return pipeline.id, None
        run = Run(pipeline_id=pipeline.id, status=status, scaleway_job_run_id="job-1", hmac_key="k")
        session.add(run)
        await session.flush()
        session.add(RunEvent(run_id=run.id, seq=0, event_type="dispatched", payload={}))
        await session.commit()
        return pipeline.id, run.id


async def _counts(sessions):
    async with sessions() as session:
        return [await session.scalar(select(func.count()).select_from(m)) for m in (Pipeline, Run, RunEvent)]


async def _race(sessions, first, second):
    """Run `first` up to its COMMIT, start `second`, let `first` commit once `second` waits on it."""
    before_commit, release = asyncio.Event(), asyncio.Event()

    async def held():
        async with sessions() as session:
            commit = session.commit

            async def held_commit():
                await session.flush()
                before_commit.set()
                await release.wait()
                await commit()

            session.commit = held_commit
            return await first(session)

    async def free():
        async with sessions() as session:
            return await second(session)

    async with asyncio.timeout(20):
        first_task = asyncio.create_task(held())
        await before_commit.wait()
        second_task = asyncio.create_task(free())
        async with sessions() as session:
            waiting = text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE application_name = current_setting('application_name') AND wait_event_type = 'Lock'"
            )
            while not second_task.done() and not await session.scalar(waiting):
                await session.rollback()
                await asyncio.sleep(0.02)
        blocked = not second_task.done()
        release.set()
        results = await asyncio.gather(first_task, second_task, return_exceptions=True)
    assert blocked, f"second request did not wait for the first: {results}"
    return results


def _delete(pipeline_id):
    return lambda session: pipelines.delete_pipeline(pipeline_id, session)


def _trigger(pipeline_id):
    return lambda session: pipelines.trigger_run(pipeline_id, RunTrigger(), session)


def _worker_event(mocker, run_id):
    mocker.patch.object(runs, "verify_run_hmac")
    event = EventIn(seq=1, event_type="cancelled", payload={})
    return lambda session: runs.append_event(run_id, event, mocker.AsyncMock(), "sig", "ts", session)


def _status_code(result):
    assert isinstance(result, HTTPException), repr(result)
    return result.status_code


def test_run_created_during_delete_survives_and_delete_is_409(mocker):
    mocker.patch.object(pipelines, "_dispatch_one")

    async def scenario():
        async with _database() as sessions:
            pipeline_id, _ = await _seed(sessions)
            created, deleted = await _race(sessions, _trigger(pipeline_id), _delete(pipeline_id))
            assert created.status == RunStatus.queued
            assert _status_code(deleted) == 409
            assert await _counts(sessions) == [1, 1, 0]

    asyncio.run(scenario())


def test_run_triggered_behind_a_delete_is_404(mocker):
    mocker.patch.object(pipelines, "_dispatch_one")

    async def scenario():
        async with _database() as sessions:
            pipeline_id, _ = await _seed(sessions)
            deleted, created = await _race(sessions, _delete(pipeline_id), _trigger(pipeline_id))
            assert deleted.id == pipeline_id
            assert _status_code(created) == 404
            assert await _counts(sessions) == [0, 0, 0]

    asyncio.run(scenario())


def test_worker_event_in_flight_is_deleted_with_its_cancelled_run(mocker):
    async def scenario():
        async with _database() as sessions:
            pipeline_id, run_id = await _seed(sessions, RunStatus.cancelled)
            event, deleted = await _race(sessions, _worker_event(mocker, run_id), _delete(pipeline_id))
            assert event is None
            assert getattr(deleted, "id", deleted) == pipeline_id
            assert await _counts(sessions) == [0, 0, 0]

    asyncio.run(scenario())


def test_worker_event_behind_a_delete_is_404(mocker):
    async def scenario():
        async with _database() as sessions:
            pipeline_id, run_id = await _seed(sessions, RunStatus.cancelled)
            deleted, event = await _race(sessions, _delete(pipeline_id), _worker_event(mocker, run_id))
            assert getattr(deleted, "id", deleted) == pipeline_id
            assert _status_code(event) == 404
            assert await _counts(sessions) == [0, 0, 0]

    asyncio.run(scenario())


def test_quota_blocked_run_is_cancelled_then_deleted(mocker):
    mocker.patch.object(runs.scaleway, "stop_job_run", side_effect=RuntimeError("job already finished"))
    mocker.patch.object(runs.scaleway, "get_job_run", return_value={"state": "succeeded"})

    async def scenario():
        async with _database() as sessions:
            pipeline_id, run_id = await _seed(sessions, RunStatus.quota_blocked)
            async with sessions() as session:
                with pytest.raises(HTTPException) as exc:
                    await pipelines.delete_pipeline(pipeline_id, session)
                assert exc.value.status_code == 409
            async with sessions() as session:
                assert (await runs.cancel_run(run_id, session)).status == RunStatus.cancelled
            async with sessions() as session:
                await pipelines.delete_pipeline(pipeline_id, session)
            assert await _counts(sessions) == [0, 0, 0]

    asyncio.run(scenario())
