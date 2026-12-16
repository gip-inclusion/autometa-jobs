"""POST /runs/{id}/cancel when Scaleway refuses the stop: only a job that is really over may be cancelled."""

import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException
from orchestrator.models import Run, RunStatus
from orchestrator.routes import runs


class NotFound(Exception):
    status_code = 404


def _cancel(mocker, job, status_after_stop=RunStatus.quota_blocked):
    """Cancel a quota_blocked run whose stop fails; `job` is what get_job_run returns or raises."""
    run = Run(id=uuid4(), status=RunStatus.quota_blocked, scaleway_job_run_id="job-1")
    session = mocker.AsyncMock()
    session.get.return_value = run
    session.refresh.side_effect = lambda r, **_: setattr(r, "status", r.status if r.finished_at else status_after_stop)
    mocker.patch.object(runs.scaleway, "stop_job_run", side_effect=RuntimeError("job already finished"))
    mocker.patch.object(runs.scaleway, "get_job_run", side_effect=[job])
    return run, session, lambda: asyncio.run(runs.cancel_run(run.id, session))


@pytest.mark.parametrize(
    "job", [{"state": "succeeded"}, {"state": "failed"}, {"state": "canceled"}, {"state": "internal_error"}, NotFound()]
)
def test_run_whose_job_is_over_is_cancelled(mocker, job):
    run, session, cancel = _cancel(mocker, job)

    cancel()

    assert run.status == RunStatus.cancelled
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("job", [{"state": "running"}, {"state": "unknown_state"}, RuntimeError("scaleway down")])
def test_stop_failure_on_a_live_or_unreadable_job_stays_a_502(mocker, job):
    run, session, cancel = _cancel(mocker, job)

    with pytest.raises(HTTPException) as exc:
        cancel()

    assert exc.value.status_code == 502
    assert run.status == RunStatus.quota_blocked
    session.commit.assert_not_awaited()


def test_result_delivered_meanwhile_is_not_overwritten(mocker):
    run, session, cancel = _cancel(mocker, {"state": "succeeded"}, status_after_stop=RunStatus.completed)

    cancel()

    assert run.status == RunStatus.completed
    session.commit.assert_not_awaited()
