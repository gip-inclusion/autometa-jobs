"""DELETE /pipelines/{id}: removes the pipeline, its runs and their events, never a pipeline still running."""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from orchestrator.auth import require_api_key
from orchestrator.models import Pipeline, Run, RunStatus
from orchestrator.routes import pipelines, runs
from orchestrator.schemas import RunTrigger


def _pipeline() -> Pipeline:
    return Pipeline(
        id=uuid4(), name="agent-veille", system_prompt="p", config={}, created_at=datetime.now(timezone.utc)
    )


def _session(mocker, pipeline, statuses=()):
    session = mocker.AsyncMock()
    session.get.return_value = pipeline
    session.scalars.return_value = list(statuses)
    return session


def test_deletes_events_then_runs_then_pipeline_in_one_commit(mocker):
    pipeline = _pipeline()
    session = _session(mocker, pipeline)

    deleted = asyncio.run(pipelines.delete_pipeline(pipeline.id, session))

    assert (deleted.id, deleted.name) == (pipeline.id, "agent-veille")
    tables = [call.args[0].table.name for call in session.execute.await_args_list]
    assert tables == ["run_events", "runs"]
    session.delete.assert_awaited_once_with(pipeline)
    session.commit.assert_awaited_once()


def test_locks_the_pipeline_then_its_runs(mocker):
    pipeline = _pipeline()
    session = _session(mocker, pipeline)

    asyncio.run(pipelines.delete_pipeline(pipeline.id, session))

    session.get.assert_awaited_once_with(Pipeline, pipeline.id, with_for_update=True)
    assert str(session.scalars.await_args.args[0]).endswith("FOR UPDATE")


def test_run_creation_and_worker_callbacks_take_the_lock_a_delete_waits_for(mocker):
    key_share = {"read": True, "key_share": True}
    session = _session(mocker, None)
    parent_id = uuid4()

    with pytest.raises(HTTPException):
        asyncio.run(pipelines.trigger_run(parent_id, RunTrigger(), session))
    session.get.assert_awaited_with(Pipeline, parent_id, with_for_update=key_share)

    with pytest.raises(HTTPException):
        asyncio.run(runs._authed_run(parent_id, mocker.AsyncMock(), "sig", "ts", session))
    session.get.assert_awaited_with(Run, parent_id, with_for_update=key_share)


@pytest.mark.parametrize(
    "pipeline,statuses,code",
    [
        (None, [], 404),
        (_pipeline(), [RunStatus.completed, RunStatus.queued], 409),
        (_pipeline(), [RunStatus.starting], 409),
        (_pipeline(), [RunStatus.running], 409),
        (_pipeline(), [RunStatus.quota_blocked], 409),
    ],
)
def test_refusals_delete_nothing(mocker, pipeline, statuses, code):
    session = _session(mocker, pipeline, statuses)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(pipelines.delete_pipeline(uuid4(), session))

    assert exc.value.status_code == code
    session.execute.assert_not_awaited()
    session.delete.assert_not_awaited()
    session.commit.assert_not_awaited()


def test_terminal_runs_do_not_block(mocker):
    pipeline = _pipeline()
    statuses = [RunStatus.completed, RunStatus.failed, RunStatus.cancelled, RunStatus.timed_out]
    session = _session(mocker, pipeline, statuses)

    asyncio.run(pipelines.delete_pipeline(pipeline.id, session))

    session.commit.assert_awaited_once()


def test_route_is_behind_the_api_key():
    route = next(r for r in pipelines.router.routes if "DELETE" in r.methods)
    assert route.path == "/pipelines/{pipeline_id}"
    assert require_api_key in [d.dependency for d in pipelines.router.dependencies]
