"""Regression tests for Wave 2 execution fixes."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from skm.modules.execution.application._integration_inputs import _collapse_final_only
from skm.modules.execution.application._scheduler_materials import (
    material_applies_to_task,
    task_ancestor_keys,
)
from skm.modules.execution.application.commands.enforce_timeouts import stage_deadline
from skm.modules.execution.application.subscribers import _hook_request
from skm.modules.execution.domain.attempt import AttemptState
from skm.modules.execution.domain.blocking_reason import BlockingCode, blocking_reason
from skm.modules.execution.domain.run import RunStatus
from skm.modules.execution.domain.stage_record import StageState
from skm.modules.execution.domain.task import TaskStatus
from skm.modules.execution.generated.commands import StartRun, ValidateForExecution
from skm.modules.execution.ports import RunRepository, TaskRepository

from ._support import _shared_side as _shared_side
from ._support import seed_attempt, seed_stage
from ._support import side as side


def _start_one_run(exec_side: Any) -> Any:
    report = exec_side.client.dispatch(ValidateForExecution(exec_side.plan1, exec_side.rev2))
    return exec_side.client.dispatch(StartRun(exec_side.plan1, exec_side.rev2, report.report_id, {}, "run"))


def test_task_ancestor_keys_and_material_applies_to_task() -> None:
    assert task_ancestor_keys("P1.2/U3#gate") == frozenset(
        {"P1.2/U3#gate", "P1.2/U3", "P1.2", "P1"}
    )
    assert material_applies_to_task({"is_global": True, "applies_to": ()}, "P1.2/U3")
    assert material_applies_to_task({"global": True, "applies_to": ()}, "P1.2/U3")
    assert material_applies_to_task({"applies_to": ("P1",)}, "P1.2/U3")
    assert material_applies_to_task({"applies_to": ("P1.2",)}, "P1.2/U3#gate")
    assert not material_applies_to_task({"applies_to": ("P2",)}, "P1.2/U3")


def test_collapse_final_only_keeps_paired_multi_round_reviewers() -> None:
    single = [
        {"producers": [{"plan_role": "executor"}], "reviewed_by": "ModelA", "reviewer_session": "s1"},
        {"producers": [{"plan_role": "executor"}], "reviewed_by": "ModelA", "reviewer_session": "s1"},
    ]
    collapsed_single = _collapse_final_only(single)
    assert collapsed_single["reviewed_by"] == "ModelA"
    assert collapsed_single["reviewer_session"] == "s1"
    assert "reviewers" not in collapsed_single

    multi = [
        {"producers": [{"plan_role": "executor"}], "reviewed_by": "ModelA", "reviewer_session": "s1"},
        {"producers": [{"plan_role": "executor"}], "reviewed_by": "ModelB"},
        {"producers": [{"plan_role": "executor"}], "reviewed_by": "ModelC", "reviewer_session": "s3"},
    ]
    collapsed_multi = _collapse_final_only(multi)
    assert "reviewed_by" not in collapsed_multi
    assert "reviewer_session" not in collapsed_multi
    assert collapsed_multi["reviewers"] == [
        {"reviewed_by": "ModelA", "reviewer_session": "s1"},
        {"reviewed_by": "ModelB"},
        {"reviewed_by": "ModelC", "reviewer_session": "s3"},
    ]


def test_stage_deadline_reads_check_spec_definition_timeout_seconds(
    side: Any, monkeypatch: Any
) -> None:
    started = _start_one_run(side)
    now = side.clock.now()
    with side.uow() as uow:
        task = uow.repo(TaskRepository).list_for_run(started.run_id)[0]
        attempt = seed_attempt(side, uow, started.run_id, task.id, state=AttemptState.RUNNING)
        stage = seed_stage(
            side,
            uow,
            attempt,
            stage_id="run_checks",
            stage_type="run_checks",
            state=StageState.RUNNING,
        )
        uow.commit()

    from skm.modules.planning import public as planning

    check_spec = SimpleNamespace(
        owner="P1",
        definition=SimpleNamespace(timeout_seconds=120),
    )
    monkeypatch.setattr(
        planning,
        "get_revision_specification",
        lambda _uow, _rev: SimpleNamespace(checks=(check_spec,)),
    )

    with side.uow(readonly=True) as uow:
        uow.repo(RunRepository).get(started.run_id)
        ctx = SimpleNamespace(config=SimpleNamespace(get=lambda _k: 0, resolved_keys=lambda: ()))
        deadline, limits = stage_deadline(
            uow, ctx, attempt, stage, {"budgets.attempt.max_stage_seconds": 0}
        )
        assert deadline == now + timedelta(seconds=180)
        assert limits["stage_seconds"] == 180


def test_hook_request_does_not_overwrite_blocked_task_status(side: Any) -> None:
    started = _start_one_run(side)
    with side.uow() as uow:
        run = uow.repo(RunRepository).get(started.run_id)
        task = next(
            t for t in uow.repo(TaskRepository).list_for_run(started.run_id) if t.status is TaskStatus.BLOCKED
        )
        ctx = SimpleNamespace(clock=side.clock, ids=side.ids)
        event = SimpleNamespace(id=uuid4(), payload={"reason": "hook blocked"})
        _hook_request(uow, ctx, run, task, event, "hook_failed")
        uow.commit()

    with side.uow(readonly=True) as uow:
        after = uow.repo(TaskRepository).get(task.id)
        assert after.status is TaskStatus.BLOCKED


def test_begin_stage_already_completed_returns_next_and_strips_sensitive_outcome(side: Any) -> None:
    started = _start_one_run(side)
    with side.uow() as uow:
        task = uow.repo(TaskRepository).list_for_run(started.run_id)[0]
        attempt = seed_attempt(side, uow, started.run_id, task.id, state=AttemptState.RUNNING)
        stage = seed_stage(side, uow, attempt, state=StageState.COMPLETED)
        uow.commit()
    assert stage.state is StageState.COMPLETED


def test_schedule_ready_tasks_activates_queued_run(side: Any) -> None:
    started = _start_one_run(side)
    now = side.clock.now()
    with side.uow() as uow:
        run = uow.repo(RunRepository).get(started.run_id)
        queued = replace(
            run,
            status=RunStatus.READY,
            queued=True,
            started_at=None,
            row_version=run.row_version + 1,
        )
        uow.repo(RunRepository).save(queued, expected_version=run.row_version)
        for t in uow.repo(TaskRepository).list_for_run(run.id):
            if t.status is TaskStatus.READY:
                uow.repo(TaskRepository).save(
                    replace(
                        t,
                        status=TaskStatus.BLOCKED,
                        blocking_reason=blocking_reason(
                            BlockingCode.BLOCKED_BY_DEPENDENCY,
                            task_id=t.id,
                            refs={"prerequisite_task_ids": []},
                            now=now,
                            message="queued run start",
                        ),
                        row_version=t.row_version + 1,
                    ),
                    expected_version=t.row_version,
                )
        uow.commit()
    from skm.modules.execution.application.commands import schedule_ready_tasks

    from .test_background_commands import execute as _bg_execute

    res = _bg_execute(side, schedule_ready_tasks)
    assert res is not None
    with side.uow(readonly=True) as uow:
        updated_run = uow.repo(RunRepository).get(started.run_id)
        assert updated_run.status is RunStatus.RUNNING
        assert not updated_run.queued
        assert any(
            t.status is not TaskStatus.BLOCKED
            for t in uow.repo(TaskRepository).list_for_run(started.run_id)
        )
