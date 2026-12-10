"""DELETE /pipelines/{id}: removes the pipeline, its runs and their events, never a pipeline still running."""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from orchestrator.auth import require_api_key
from orchestrator.models import Pipeline
from orchestrator.routes import pipelines


def _pipeline() -> Pipeline:
    return Pipeline(
        id=uuid4(), name="agent-veille", system_prompt="p", config={}, created_at=datetime.now(timezone.utc)
    )


def _session(mocker, pipeline, in_progress=None):
    session = mocker.AsyncMock()
    session.get.return_value = pipeline
    session.scalar.return_value = in_progress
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


def test_in_progress_check_excludes_only_terminal_statuses(mocker):
    pipeline = _pipeline()
    session = _session(mocker, pipeline)

    asyncio.run(pipelines.delete_pipeline(pipeline.id, session))

    sql = str(session.scalar.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "NOT IN" in sql
    assert all(status in sql for status in ("completed", "failed", "cancelled", "timed_out"))
    assert not any(status in sql for status in ("queued", "starting", "running", "quota_blocked"))


@pytest.mark.parametrize(
    "pipeline,in_progress,code",
    [
        (None, None, 404),
        (_pipeline(), uuid4(), 409),
    ],
)
def test_refusals_delete_nothing(mocker, pipeline, in_progress, code):
    session = _session(mocker, pipeline, in_progress)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(pipelines.delete_pipeline(uuid4(), session))

    assert exc.value.status_code == code
    session.execute.assert_not_awaited()
    session.delete.assert_not_awaited()
    session.commit.assert_not_awaited()


def test_route_is_behind_the_api_key():
    route = next(r for r in pipelines.router.routes if "DELETE" in r.methods)
    assert route.path == "/pipelines/{pipeline_id}"
    assert require_api_key in [d.dependency for d in pipelines.router.dependencies]
